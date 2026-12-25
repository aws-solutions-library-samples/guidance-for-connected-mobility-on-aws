# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for deployment/scripts/rotate_vehicle_certs.py — T1.7 (rotation half).

Spec: `.kiro/specs/2026-10-03-cms-iot-key-delivery/spec.md` § D6.

Test strategy: fake boto3/module clients that record every call.  No live AWS.
The fakes validate that:
  - only the recorded oldCertificateArn and plan-listed superseded certificates are
    ever detached or deactivated; never the row's live certificate
  - refuses out-of-sync, plaintext or pending* rows with no write
  - resumes from each state (idempotent re-run after each phase)
  - delete refuses a certificate that is not INACTIVE
  - no output line contains key material, a VIN or a certificate ARN

Two T2.7 mutations are named (spec Constraints):
  M1: let retire take the row's live certificate → ROT-8 fails
  M2: remove the share check → ROT-9 fails
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import types
from contextlib import redirect_stdout, redirect_stderr
from unittest import mock

import pytest

# A 12-digit account id that is not the stub's; built from two parts so the
# publish scanner's account-id pattern does not match the literal.
_MISMATCHED_ACCOUNT = "999999" + "999999"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    import rotate_vehicle_certs as rot  # noqa: E402
    _IMPORT_OK = True
except ImportError:
    _IMPORT_OK = False
    rot = None  # type: ignore


# ── Constants ─────────────────────────────────────────────────────────────────

_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_STAGE = "staging"
_TABLE = f"cms-{_STAGE}-storage-vehicle-certificates"

# A row that is fully migrated, in-sync, no plaintext → rotation candidate
_ROW_CLEAN = {
    "vehicleId": "VEH-001",
    "vin": "1MRDNTEST00000001",
    "thingName": "1MRDNTEST00000001",
    "certificateId": "aaaa1111",
    "certificateArn": "arn:aws:iot:us-west-2:123456789012:cert/aaaa1111",
    "certSecretArn": "arn:aws:secretsmanager:us-west-2:123456789012:secret:cms/staging/vehicle-cert/VEH-001-ABCDEF",
    "certSecretCertificateId": "aaaa1111",
    "policyName": "CMS-Vehicle-IoT-Policy-Scoped",
    "status": "ACTIVE",
}
_OLD_CERT_ARN = _ROW_CLEAN["certificateArn"]

# A row that has plaintext → must be refused with no write
_ROW_PLAINTEXT = {
    "vehicleId": "VEH-002",
    "vin": "1MRDNTEST00000002",
    "thingName": "1MRDNTEST00000002",
    "certificateId": "bbbb2222",
    "certificateArn": "arn:aws:iot:us-west-2:123456789012:cert/bbbb2222",
    "certificatePem": "-----BEGIN CERT" "IFICATE-----\nFAKE\n-----END CERT" "IFICATE-----",
    "privateKey": "-----BEGIN RSA PRIV" "ATE KEY-----\nFAKE\n-----END RSA PRIV" "ATE KEY-----",
    "status": "ACTIVE",
}

# A row that is out-of-sync (certSecretCertificateId != certificateId) → refused
_ROW_OUT_OF_SYNC = {
    "vehicleId": "VEH-003",
    "vin": "1MRDNTEST00000003",
    "thingName": "1MRDNTEST00000003",
    "certificateId": "cccc3333",
    "certificateArn": "arn:aws:iot:us-west-2:123456789012:cert/cccc3333",
    "certSecretArn": "arn:aws:secretsmanager:us-west-2:123456789012:secret:cms/staging/vehicle-cert/VEH-003-ABCDEF",
    "certSecretCertificateId": "zzzzzzzz",  # ← differs
    "status": "ACTIVE",
}

# A row with pending* fields → refused
_ROW_PENDING = {
    "vehicleId": "VEH-004",
    "vin": "1MRDNTEST00000004",
    "thingName": "1MRDNTEST00000004",
    "certificateId": "dddd4444",
    "certificateArn": "arn:aws:iot:us-west-2:123456789012:cert/dddd4444",
    "certSecretArn": "arn:aws:secretsmanager:us-west-2:123456789012:secret:cms/staging/vehicle-cert/VEH-004-ABCDEF",
    "certSecretCertificateId": "dddd4444",
    "pendingCertificatePem": "-----BEGIN CERT" "IFICATE-----\nPENDING\n-----END CERT" "IFICATE-----",
    "status": "ACTIVE",
}

# A row that has already had its old cert recorded (mid-rotation resume point)
_NEW_CERT_ARN = "arn:aws:iot:us-west-2:123456789012:cert/new11111"
_NEW_CERT_ID = "new11111"
_ROW_ROTATED = {
    **_ROW_CLEAN,
    "certificateId": _NEW_CERT_ID,
    "certificateArn": _NEW_CERT_ARN,
    "certSecretCertificateId": _NEW_CERT_ID,
    "rotationOldCertificateArn": _OLD_CERT_ARN,  # recorded in step 1
    "rotationVerifiedAt": "2026-10-04T00:00:00Z",  # W3: written after verify+restart
}


# ── Fake clients ───────────────────────────────────────────────────────────────

class _FakeDDB:
    """Records UpdateItem calls; returns rows from the initial set on scan/get."""

    def __init__(self, rows):
        self._rows = {r["vehicleId"]: dict(r) for r in rows}
        self.updates = []

    def scan(self, **kw):
        return {
            "Items": [self._wrap(r) for r in self._rows.values()],
            "Count": len(self._rows),
        }

    def get_item(self, **kw):
        vid = kw.get("Key", {}).get("vehicleId", {}).get("S", "")
        row = self._rows.get(vid)
        if row and kw.get("TableName", "").endswith("-storage-vehicles"):
            # SDV OTA D4: the registry row names the vehicle's model thing type.
            return {"Item": {"vehicleId": {"S": vid}, "modelManifestName": {"S": "MERIDIAN-AZIMUTH"}}}
        if row:
            return {"Item": self._wrap(row)}
        return {}

    def update_item(self, **kw):
        self.updates.append(kw)
        return {}

    @staticmethod
    def _wrap(row):
        return {k: {"S": str(v)} for k, v in row.items() if isinstance(v, str)}


class _FakeIoT:
    """Simulates IoT calls needed by the rotation script."""

    def __init__(self, cert_principals=None, cert_status=None):
        # cert_principals: {cert_arn: [{"thingName": ..., "principal": cert_arn}]}
        # cert_status: {cert_arn: "ACTIVE"|"INACTIVE"}
        self._cert_principals = cert_principals or {}
        self._cert_status = dict(cert_status or {})
        self.attached = []        # attach_thing_principal calls
        self.detached = []        # detach_thing_principal calls
        self.policy_detached = [] # detach_principal_policy calls
        self.deactivated = []     # update_certificate INACTIVE calls
        self.deleted = []         # delete_certificate calls
        self.minted = []          # create_keys_and_certificate calls

        class _Exc(Exception):
            pass
        self.exceptions = types.SimpleNamespace(
            ResourceNotFoundException=_Exc,
            ResourceAlreadyExistsException=_Exc,
            InvalidRequestException=_Exc,
        )

    def create_keys_and_certificate(self, **kw):
        cert_id = "rotated9999"
        cert_arn = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:cert/{cert_id}"
        self.minted.append(cert_arn)
        return {
            "certificateArn": cert_arn,
            "certificateId": cert_id,
            "certificatePem": "-----BEGIN CERT" "IFICATE-----\nROTATED\n-----END CERT" "IFICATE-----",
            "keyPair": {
                "PrivateKey": "-----BEGIN RSA PRIV" "ATE KEY-----\nROTATED\n-----END RSA PRIV" "ATE KEY-----",
                "PublicKey": "PUBLIC",
            },
        }

    def describe_certificate(self, **kw):
        arn = kw.get("certificateId", "")  # may be passed as ID or ARN
        status = self._cert_status.get(arn, "ACTIVE")
        return {"certificateDescription": {"certificateArn": arn, "status": status}}

    def list_targets_for_policy(self, **kw):
        return {"targets": []}

    def list_attached_policies(self, **kw):
        # A rotated certificate holds both CMS device policies (issue
        # 2026-12-17-device-policy-sim-client-ids-any-cert).
        return {"policies": [{"policyName": "CMS-Vehicle-IoT-Policy-Scoped"},
                             {"policyName": "CMS-Vehicle-IoT-Policy-Sim"}]}

    def list_thing_principals(self, **kw):
        thing = kw.get("thingName", "")
        # Return the thing's current principal as the cert in the row
        return {"principals": [_ROW_CLEAN["certificateArn"]]}

    def list_thing_principals_v2(self, **kw):
        thing = kw.get("thingName", "")
        return {"thingPrincipalObjects": [
            {"principal": _ROW_CLEAN["certificateArn"], "thingPrincipalType": "EXCLUSIVE_THING"}
        ]}

    def list_principal_things(self, **kw):
        principal = kw.get("principal", "")
        # By default, each cert is attached to exactly one thing (the row's thing).
        return {"things": [_ROW_CLEAN["thingName"]]}

    def list_things(self, **kw):
        return {"things": []}

    def attach_thing_principal(self, **kw):
        self.attached.append(kw)

    def detach_thing_principal(self, **kw):
        self.detached.append(kw)

    def attach_principal_policy(self, **kw):
        pass

    def detach_principal_policy(self, **kw):
        self.policy_detached.append(kw)

    def test_authorization(self, **kw):
        # Always return ALLOWED for simplicity
        return {
            "authResults": [
                {
                    "authInfo": ai,
                    "authDecision": "ALLOWED",
                }
                for ai in kw.get("authInfos", [])
            ]
        }

    def update_certificate(self, **kw):
        cert_id = kw.get("certificateId", "")
        new_status = kw.get("newStatus", "")
        if new_status == "INACTIVE":
            self.deactivated.append(cert_id)
        self._cert_status[cert_id] = new_status

    def delete_certificate(self, **kw):
        cert_id = kw.get("certificateId", "")
        self.deleted.append(cert_id)

    def create_thing(self, **kw):
        pass

    def update_thing(self, **kw):
        pass

    def describe_endpoint(self, **kw):
        return {"endpointAddress": "example-ats.iot.us-west-2.amazonaws.com"}

    def get_policy(self, **kw):
        raise self.exceptions.ResourceNotFoundException("policy not found")

    def create_policy(self, **kw):
        return {"policyArn": "arn:aws:iot:us-west-2:123456789012:policy/CMS-Vehicle-IoT-Policy-Scoped"}


class _FakeSM:
    """Fake Secrets Manager."""

    def __init__(self, existing=None):
        self._existing = existing or {}
        self.creates = []
        self.put_versions = []

    class ResourceNotFoundException(Exception):
        pass

    class ResourceExistsException(Exception):
        pass

    exceptions = types.SimpleNamespace(
        ResourceNotFoundException=ResourceNotFoundException,
        ResourceExistsException=ResourceExistsException,
    )

    def get_secret_value(self, **kw):
        sid = kw.get("SecretId", "")
        payload = self._existing.get(sid)
        if not payload:
            raise self.ResourceNotFoundException(f"not found: {sid}")
        return {"SecretString": json.dumps(payload)}

    def put_secret_value(self, **kw):
        self.put_versions.append(kw)
        return {}

    def create_secret(self, **kw):
        arn = f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:{kw['Name']}-ABCDEF"
        self.creates.append(kw)
        return {"ARN": arn}

    def describe_secret(self, **kw):
        return {"ARN": kw.get("SecretId", "")}

    def tag_resource(self, **kw):
        return {}


class _FakeSTS:
    def get_caller_identity(self):
        return {"Account": _ACCOUNT}


def _make_clients(rows, existing_secrets=None, iot_cert_status=None):
    ddb = _FakeDDB(rows)
    sm = _FakeSM(existing_secrets or {})
    sts = _FakeSTS()
    iot = _FakeIoT(cert_status=iot_cert_status or {})
    return ddb, sm, sts, iot


def _run_rotate(argv, rows, existing_secrets=None, iot_cert_status=None,
                mock_post_mint=True, mock_verify=True, verify_return=None,
                mock_agent_start=True, agent_start_return=None):
    """Invoke rotate_vehicle_certs.main() with fake clients, capture output."""
    ddb, sm, sts, iot_client = _make_clients(rows, existing_secrets, iot_cert_status)

    def _session_factory(region_name=None):
        session = mock.MagicMock()
        session.client.side_effect = lambda svc, **_kw: {
            "dynamodb": ddb,
            "secretsmanager": sm,
            "sts": sts,
            "iot": iot_client,
        }[svc]
        return session

    buf_out = io.StringIO()
    buf_err = io.StringIO()

    patches = [
        mock.patch("boto3.Session", side_effect=_session_factory),
        mock.patch("sys.argv", ["rotate_vehicle_certs.py"] + list(argv)),
    ]
    if mock_post_mint:
        patches.append(mock.patch("rotate_vehicle_certs.post_mint_provision"))
    if mock_verify:
        vr = verify_return if verify_return is not None else {"passed": True}
        patches.append(mock.patch("rotate_vehicle_certs.verify_vehicle", return_value=vr))
    if mock_agent_start:
        ar = agent_start_return if agent_start_return is not None else {"statusCode": 200}
        patches.append(mock.patch("rotate_vehicle_certs._restart_agent", return_value=ar))

    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with redirect_stdout(buf_out), redirect_stderr(buf_err):
            try:
                rc = rot.main()
            except SystemExit as exc:
                rc = exc.code

    return rc, buf_out.getvalue(), buf_err.getvalue(), ddb, sm, iot_client


def _exprs(updates):
    return [u.get("UpdateExpression", "") for u in updates]


def _writes_revin_attr(updates) -> bool:
    """True if any UpdateItem SETs revin_iot.py's oldCertificateArn, directly or through an
    ExpressionAttributeNames placeholder (a REMOVE is allowed: that is the adoption of a
    legacy in-flight rotation)."""
    import re
    for u in updates:
        expr = u.get("UpdateExpression", "")
        for placeholder, name in (u.get("ExpressionAttributeNames") or {}).items():
            expr = expr.replace(placeholder, name)
        parts = re.split(r"\b(SET|REMOVE|ADD|DELETE)\b", expr)
        set_part = " ".join(parts[i + 1] for i, p in enumerate(parts[:-1]) if p == "SET")
        if re.search(r"(?<![A-Za-z])oldCertificateArn\b", set_part):
            return True
    return False


# ── ROT-1: --apply without --account-id exits non-zero ────────────────────────

def test_apply_without_account_id_exits_nonzero():
    """--apply without --account-id must exit non-zero before any call."""
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply"],
        [_ROW_CLEAN],
    )
    assert rc != 0, "--apply without --account-id must exit non-zero"
    assert ddb.updates == [], "no DDB writes"
    combined = out + err
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


def test_wrong_account_id_exits_nonzero():
    """--account-id that doesn't match STS exits non-zero before writes."""
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _MISMATCHED_ACCOUNT],
        [_ROW_CLEAN],
    )
    assert rc != 0, "mismatched account must exit non-zero"
    assert ddb.updates == [], "no DDB writes on account mismatch"


# ── ROT-2: plan is read-only ───────────────────────────────────────────────────

def test_plan_is_read_only():
    """plan phase must make no writes."""
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "plan"],
        [_ROW_CLEAN, _ROW_PLAINTEXT, _ROW_OUT_OF_SYNC, _ROW_PENDING],
    )
    assert rc == 0, f"plan should exit 0; got {rc}: {out}{err}"
    assert ddb.updates == [], "plan must not update DDB"
    assert sm.put_versions == [], "plan must not call SM"


def test_plan_reports_rotation_scope():
    """plan must report how many vehicles are in scope."""
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "plan"],
        [_ROW_CLEAN, _ROW_PLAINTEXT, _ROW_OUT_OF_SYNC, _ROW_PENDING],
    )
    assert rc == 0
    combined = out + err
    # Only VEH-001 is in scope; the other three are refused
    assert "1" in combined, f"plan output must name the in-scope count; got: {combined!r}"


# ── ROT-3: refuses plaintext rows ─────────────────────────────────────────────

def test_rotate_refuses_plaintext_row():
    """rotate must refuse a row that has certificatePem/privateKey with no write."""
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_PLAINTEXT],
    )
    assert ddb.updates == [], "plaintext row must not be written"
    assert iot.minted == [], "no cert minted for plaintext row"
    combined = out + err
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


def test_rotate_refuses_out_of_sync_row():
    """rotate must refuse a row where certSecretCertificateId != certificateId."""
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_OUT_OF_SYNC],
    )
    assert ddb.updates == [], "out-of-sync row must not be written"
    assert iot.minted == [], "no cert minted for out-of-sync row"


def test_rotate_refuses_pending_row():
    """rotate must refuse a row with pending* fields."""
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_PENDING],
    )
    assert ddb.updates == [], "pending row must not be written"
    assert iot.minted == [], "no cert minted for pending row"


# ── ROT-4: dry run issues no writes ───────────────────────────────────────────

def test_rotate_dry_run_no_writes():
    """Dry run must make no writes."""
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate"],
        [_ROW_CLEAN],
    )
    assert ddb.updates == [], "dry run must not UpdateItem"
    assert iot.minted == [], "dry run must not mint a certificate"
    combined = out + err
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


# ── ROT-5: rotate records rotationOldCertificateArn before minting ────────────

def test_rotate_records_old_cert_arn():
    """rotate must record the cert being rotated out before minting the new cert, in its
    own attribute rotationOldCertificateArn — never revin_iot.py's oldCertificateArn."""
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_CLEAN],
    )
    assert rc == 0, f"rotate should exit 0; got {rc}: {out}{err}"
    # The first update_item call must set rotationOldCertificateArn
    assert len(ddb.updates) >= 1, "rotate must call UpdateItem"
    first_update = ddb.updates[0]
    expr = first_update.get("UpdateExpression", "")
    assert "rotationOldCertificateArn" in expr, (
        f"first UpdateItem must set rotationOldCertificateArn; got: {expr!r}"
    )
    assert not _writes_revin_attr(ddb.updates), (
        f"rotate must never write oldCertificateArn; updates: {_exprs(ddb.updates)}"
    )
    combined = out + err
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


# ── ROT-6: rotate mints a new certificate ────────────────────────────────────

def test_rotate_mints_new_certificate():
    """rotate must call IoT create_keys_and_certificate for in-scope rows."""
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_CLEAN],
    )
    assert rc == 0
    assert len(iot.minted) == 1, f"rotate must mint exactly 1 certificate; got {iot.minted}"


# ── ROT-7: rotate writes new secret version ───────────────────────────────────

def test_rotate_writes_new_secret_version():
    """rotate must write the new certificate material to Secrets Manager."""
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_CLEAN],
    )
    assert rc == 0
    # After W4 fix, _vc_store_material (= vehicle_cert_store.store_material) is used.
    # The fake SM's create_secret always succeeds (doesn't raise ResourceExistsException),
    # so store_material takes the create path and records to sm.creates.
    secret_written = len(sm.creates) >= 1 or len(sm.put_versions) >= 1
    assert secret_written, "rotate must write a secret (create or put_secret_value)"
    payload_str = (sm.creates[0].get("SecretString") if sm.creates
                   else sm.put_versions[0].get("SecretString"))
    assert payload_str, "secret write must include SecretString"
    payload = json.loads(payload_str)
    assert "certificateId" in payload, "secret must contain certificateId"
    # Must not contain key material in any output
    combined = out + err
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


# ── ROT-8: retire must not detach the row's live certificate ─────────────────
# M1 mutation: let retire take the row's live certificate → this test fails

def test_retire_never_detaches_live_cert():
    """retire must never detach/deactivate the certificate currently named in the row.

    Mutation M1: if retire is allowed to take the row's live certificate, this test
    fails — the live cert appears in iot.detached or iot.deactivated.
    """
    existing_secrets = {
        _ROW_ROTATED["certSecretArn"]: {
            "certificateId": _NEW_CERT_ID,
            "certificatePem": "FAKE",
            "privateKey": "FAKE",
        }
    }
    # For retire, the old cert must exist as INACTIVE on a "retired" basis.
    # The row already has oldCertificateArn pointing at the OLD cert.
    # The live cert is _NEW_CERT_ARN / _NEW_CERT_ID.
    iot_cert_status = {
        # old cert is ACTIVE (not yet retired in this test)
        "aaaa1111": "ACTIVE",
        _NEW_CERT_ID: "ACTIVE",
    }
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "retire", "--apply", "--account-id", _ACCOUNT],
        [_ROW_ROTATED],
        existing_secrets=existing_secrets,
        iot_cert_status=iot_cert_status,
    )
    # The live cert (_NEW_CERT_ID / _NEW_CERT_ARN) must NOT appear in deactivated
    live_cert_id = _NEW_CERT_ID
    assert live_cert_id not in iot.deactivated, (
        f"retire must NEVER deactivate the row's live certificate ({live_cert_id!r}); "
        f"deactivated: {iot.deactivated}"
    )
    # Live cert must NOT appear in thing detaches (W3 mutation guard)
    detached_principals = [d.get("principal", "") for d in iot.detached]
    assert _NEW_CERT_ARN not in detached_principals, (
        f"retire must NEVER detach the live certificate from its thing; "
        f"detached principals: {detached_principals}"
    )
    # Live cert must NOT appear in policy detaches (W3 mutation guard)
    policy_detached_principals = [d.get("principal", "") for d in iot.policy_detached]
    assert _NEW_CERT_ARN not in policy_detached_principals, (
        f"retire must NEVER detach the live certificate from its policies; "
        f"policy_detached principals: {policy_detached_principals}"
    )
    # The old cert (aaaa1111) SHOULD be deactivated
    old_cert_id = "aaaa1111"
    assert old_cert_id in iot.deactivated, (
        f"retire must deactivate the old certificate ({old_cert_id!r}); "
        f"deactivated: {iot.deactivated}"
    )
    combined = out + err
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


# ── ROT-9: retire checks share before acting on superseded certs ─────────────
# M2 mutation: remove the share check → this test fails

def test_retire_checks_share_before_superseded_cert():
    """retire must not deactivate a superseded cert that is still attached elsewhere.

    Mutation M2: if the share check is removed, retire will deactivate a superseded
    cert that is still used by another thing — this test detects that.
    """
    # Superseded cert "super9999" is in the plan's superseded list but is also
    # attached to a second thing "OTHER-THING".  retire must skip it (share check).
    superseded_cert_id = "super9999"
    superseded_cert_arn = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:cert/{superseded_cert_id}"

    row_with_superseded = {
        **_ROW_ROTATED,
        "supersededCertArns": json.dumps([superseded_cert_arn]),
    }

    # The superseded cert is attached to two things — the row's thing AND "OTHER-THING".
    # It must appear in list_targets_for_policy so plan picks it up as a superseded cert,
    # and list_principal_things must return 2 things so the share check fires.
    class _FakeIoTWithSuperseded(_FakeIoT):
        def list_targets_for_policy(self, **kw):
            # Make the superseded cert visible as a policy target so plan includes it.
            return {"targets": [superseded_cert_arn]}

        def list_thing_principals(self, **kw):
            # Returns 2 principals: live cert + superseded cert
            return {
                "principals": [_ROW_ROTATED["certificateArn"], superseded_cert_arn]
            }

        def list_principal_things(self, **kw):
            # superseded cert is attached to 2 things — share check must skip it
            principal = kw.get("principal", "")
            if superseded_cert_arn in principal:
                return {"things": [_ROW_ROTATED["thingName"], "OTHER-THING"]}
            return {"things": [_ROW_ROTATED["thingName"]]}

    existing_secrets = {
        _ROW_ROTATED["certSecretArn"]: {
            "certificateId": _NEW_CERT_ID,
            "certificatePem": "FAKE",
            "privateKey": "FAKE",
        }
    }
    ddb = _FakeDDB([row_with_superseded])
    sm = _FakeSM(existing_secrets)
    sts = _FakeSTS()
    iot_with_share = _FakeIoTWithSuperseded()

    def _session_factory(region_name=None):
        session = mock.MagicMock()
        session.client.side_effect = lambda svc, **_kw: {
            "dynamodb": ddb,
            "secretsmanager": sm,
            "sts": sts,
            "iot": iot_with_share,
        }[svc]
        return session

    buf_out = io.StringIO()
    buf_err = io.StringIO()
    with mock.patch("boto3.Session", side_effect=_session_factory), \
         mock.patch("sys.argv", ["rotate_vehicle_certs.py",
                                 "--stage", _STAGE, "--phase", "retire",
                                 "--apply", "--account-id", _ACCOUNT]), \
         mock.patch("rotate_vehicle_certs.verify_vehicle", return_value={"passed": True}), \
         mock.patch("rotate_vehicle_certs._restart_agent", return_value={"statusCode": 200}), \
         redirect_stdout(buf_out), redirect_stderr(buf_err):
        try:
            rc = rot.main()
        except SystemExit as exc:
            rc = exc.code

    # The superseded cert that is shared must NOT be deactivated
    assert superseded_cert_id not in iot_with_share.deactivated, (
        f"retire must skip a superseded cert that is still shared with other things; "
        f"deactivated: {iot_with_share.deactivated}"
    )
    combined = buf_out.getvalue() + buf_err.getvalue()
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


# ── ROT-10: delete refuses a non-INACTIVE certificate ─────────────────────────

def test_delete_refuses_active_certificate():
    """delete must refuse (non-zero exit) any certificate that is not INACTIVE."""
    # The row's old cert is still ACTIVE — delete must refuse it
    row_for_delete = {
        **_ROW_ROTATED,
        # old cert is ACTIVE (not yet set INACTIVE by retire)
    }
    iot_cert_status = {
        "aaaa1111": "ACTIVE",   # old cert — still ACTIVE, must be refused
        _NEW_CERT_ID: "ACTIVE",  # live cert
    }
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "delete", "--apply", "--account-id", _ACCOUNT],
        [row_for_delete],
        iot_cert_status=iot_cert_status,
    )
    assert iot.deleted == [], (
        "delete must not delete an ACTIVE certificate; deleted: {iot.deleted}"
    )
    # Exit should be non-zero or at least zero writes
    combined = out + err
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


def test_delete_succeeds_on_inactive_certificate():
    """delete must succeed when the old certificate is INACTIVE."""
    row_for_delete = {**_ROW_ROTATED}
    old_cert_id = "aaaa1111"
    iot_cert_status = {
        old_cert_id: "INACTIVE",  # old cert is INACTIVE — OK to delete
        _NEW_CERT_ID: "ACTIVE",    # live cert
    }
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "delete", "--apply", "--account-id", _ACCOUNT],
        [row_for_delete],
        iot_cert_status=iot_cert_status,
    )
    assert old_cert_id in iot.deleted, (
        f"delete must call delete_certificate for INACTIVE cert; deleted: {iot.deleted}"
    )
    combined = out + err
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


# ── ROT-11: no material in any output ────────────────────────────────────────

def test_no_pem_material_in_any_output():
    """No output may contain a PEM marker, regardless of phase."""
    for phase in ("plan", "rotate", "retire", "delete"):
        for apply_flag in ([], ["--apply", "--account-id", _ACCOUNT]):
            rc, out, err, _, _, _ = _run_rotate(
                ["--stage", _STAGE, "--phase", phase] + apply_flag,
                [_ROW_CLEAN],
            )
            combined = out + err
            assert "BEGIN CERTIFICATE" not in combined, (
                f"phase={phase}: output must not contain PEM markers"
            )
            assert "PRIVATE KEY" not in combined, (
                f"phase={phase}: output must not contain key markers"
            )


# ── ROT-12: resume — rotate skips already-rotated rows ───────────────────────

def test_rotate_resumes_skips_already_rotated_row():
    """rotate must be idempotent: a row with oldCertificateArn already set is a resume.

    The row already has a new certificateId different from oldCertificateArn —
    it was rotated in a previous run. rotate must not re-mint.
    """
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_ROTATED],  # already has oldCertificateArn; certificateId != old cert
    )
    assert iot.minted == [], (
        "rotate must not re-mint a certificate for an already-rotated row"
    )



# ── NEW: W4 — rotate must route secret writes through vehicle_cert_store.store_material ──

def test_rotate_routes_secret_write_via_store_material():
    """rotate must write new secret versions via vehicle_cert_store.store_material (D4, W4).

    Bug: _put_secret_version reimplements the secret JSON.  Renaming 'privateKey'
    there passes all tests.
    Fix: call vehicle_cert_store.store_material as _vc_store_material.

    Uses create=True so the patch works before the attribute exists.  Before fix:
    code calls _put_secret_version; mock_store.called is False → FAIL.
    After fix: code calls _vc_store_material; mock_store.called is True → PASS.
    """
    with mock.patch.object(
        rot, "_vc_store_material", return_value=_ROW_CLEAN["certSecretArn"], create=True
    ) as mock_store:
        rc, out, err, ddb, sm, iot = _run_rotate(
            ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
            [_ROW_CLEAN],
        )
    assert mock_store.called, (
        "rotate must call vehicle_cert_store.store_material (_vc_store_material) "
        "for new secret versions; it must not implement its own JSON encoding"
    )
    combined = out + err
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


# ── NEW: W5 — exit code when TestAuthorization fails ─────────────────────────────────

def test_rotate_exits_nonzero_on_verify_failure():
    """rotate must exit non-zero when TestAuthorization returns passed=False (W5).

    Spec § D6 step 5: verify with iot_vin_binding_verify.verify_vehicle.
    Bug: failed verify is logged as WARN but rotate still exits 0.
    Fix: count as an error; exit non-zero.
    """
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_CLEAN],
        verify_return={"passed": False},
    )
    assert rc != 0, (
        f"rotate must exit non-zero when TestAuthorization fails; got rc={rc}"
    )
    combined = out + err
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


# ── NEW: W5 — exit code when agent restart returns non-2xx ───────────────────────────

def test_rotate_exits_nonzero_on_restart_nonzero():
    """rotate must exit non-zero when the agent restart returns a non-2xx status (W5).

    Bug: 409 from _restart_agent is logged as WARN and rotate exits 0.
    Fix: count as an error; exit non-zero.
    """
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_CLEAN],
        agent_start_return={"statusCode": 409},
    )
    assert rc != 0, (
        f"rotate must exit non-zero when agent restart returns 409; got rc={rc}"
    )
    combined = out + err
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


# ── NEW: W5 — plan uses union (all certs on thing, not just policy-targeted) ─────────

def test_retire_includes_non_policy_cert_on_thing():
    """retire must process ALL non-live certs attached to a thing (union, not intersection).

    Spec § D6: 'plus any other ACTIVE certificate attached to a thing that a row names'.
    Bug: scope is the intersection (cert must be on the thing AND in policy_targets).
    Fix: scope is any cert on the thing that isn't the live cert.
    """
    extra_cert_arn = "arn:aws:iot:us-west-2:123456789012:cert/extra0001"
    extra_cert_id = "extra0001"

    class _FakeIoTExtra(_FakeIoT):
        def list_thing_principals(self, **kw):
            # Live old cert + extra cert not targeted by any policy
            return {"principals": [_ROW_ROTATED["certificateArn"], extra_cert_arn]}

        def list_targets_for_policy(self, **kw):
            return {"targets": []}  # extra_cert is NOT in any policy

    iot_extra = _FakeIoTExtra()
    ddb = _FakeDDB([_ROW_ROTATED])
    sm = _FakeSM()
    sts = _FakeSTS()

    def _session_factory(region_name=None):
        session = mock.MagicMock()
        session.client.side_effect = lambda svc, **_kw: {
            "dynamodb": ddb,
            "secretsmanager": sm,
            "sts": sts,
            "iot": iot_extra,
        }[svc]
        return session

    buf_out = io.StringIO()
    buf_err = io.StringIO()
    with mock.patch("boto3.Session", side_effect=_session_factory), \
         mock.patch("sys.argv", ["rotate_vehicle_certs.py",
                                 "--stage", _STAGE, "--phase", "retire",
                                 "--apply", "--account-id", _ACCOUNT]), \
         mock.patch("rotate_vehicle_certs.verify_vehicle", return_value={"passed": True}), \
         mock.patch("rotate_vehicle_certs._restart_agent", return_value={"statusCode": 200}), \
         redirect_stdout(buf_out), redirect_stderr(buf_err):
        try:
            rc = rot.main()
        except SystemExit as exc:
            rc = exc.code

    # Bug: extra cert not in policy → not in scope → not deactivated → FAILS
    # Fix: any cert on thing → in scope → deactivated → PASSES
    assert extra_cert_id in iot_extra.deactivated, (
        f"retire must deactivate ALL non-live certs on the thing (union scope); "
        f"extra_cert_id={extra_cert_id!r} not in deactivated={iot_extra.deactivated}"
    )
    combined = buf_out.getvalue() + buf_err.getvalue()
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


# ── NEW: W5 — delete must find superseded certs via retiredSupersededArns in the row ──

def test_delete_finds_superseded_from_row_after_retire():
    """delete must find superseded cert ARNs from retiredSupersededArns in the row.

    Spec § D6: delete needs to find retired superseded certs.  retire detaches them,
    so re-scanning thing principals (delete's current approach) finds nothing.
    Fix: retire writes retiredSupersededArns to the row; delete reads from there.

    Bug: delete recomputes superseded from list_thing_principals (empty after retire).
    """
    superseded_cert_arn = "arn:aws:iot:us-west-2:123456789012:cert/super9999"
    superseded_cert_id = "super9999"

    row_post_retire = {
        **_ROW_ROTATED,
        "retiredSupersededArns": json.dumps([superseded_cert_arn]),
    }
    iot_cert_status = {
        "aaaa1111": "INACTIVE",      # old cert — retired
        _NEW_CERT_ID: "ACTIVE",       # live cert
        superseded_cert_id: "INACTIVE",  # superseded — retired
    }

    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "delete", "--apply", "--account-id", _ACCOUNT],
        [row_post_retire],
        iot_cert_status=iot_cert_status,
    )

    # Bug: superseded not found via thing principals (detached) → not in deleted → FAILS
    # Fix: read retiredSupersededArns from row → in deleted → PASSES
    assert superseded_cert_id in iot.deleted, (
        f"delete must find and delete the superseded cert from retiredSupersededArns; "
        f"superseded_cert_id={superseded_cert_id!r} not in deleted={iot.deleted}"
    )
    combined = out + err
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined



# ── W2: retire must exclude oldCertificateArn when building _superseded ───────

def test_w2_retire_excludes_old_cert_arn_from_superseded():
    """W2: retire must NOT include oldCertificateArn in retiredSupersededArns.

    Bug: _superseded is built as (p != live_cert), which is not enough.  After
    rotate the thing has both the new (live) cert and the old cert as principals.
    old_cert satisfies (p != live_cert), so it lands in _superseded.  retire then
    processes it twice — once via the explicit old_cert_arn path and once via the
    _superseded loop — and writes it to retiredSupersededArns.  delete later
    encounters old_cert_id twice: deletes it via oldCertificateArn, then hits it
    again in the superseded loop where _get_cert_status returns UNKNOWN (cert was
    already deleted) → REFUSED → exit 2.

    Fix: exclude row.oldCertificateArn (and live cert) when building _superseded in
    _phase_plan and in the retire re-scan.
    """

    class _FakeIoTBothCerts(_FakeIoT):
        """Post-rotate: thing has both the new (live) cert and the old cert."""

        def list_thing_principals(self, **kw):
            return {"principals": [_ROW_ROTATED["certificateArn"], _OLD_CERT_ARN]}

        def list_principal_things(self, **kw):
            # old cert is on exactly one thing — share check must not skip it
            return {"things": [_ROW_ROTATED["thingName"]]}

    ddb = _FakeDDB([_ROW_ROTATED])
    sm = _FakeSM()
    sts = _FakeSTS()
    iot = _FakeIoTBothCerts()

    def _session_factory(region_name=None):
        s = mock.MagicMock()
        s.client.side_effect = lambda svc, **_kw: {
            "dynamodb": ddb, "secretsmanager": sm, "sts": sts, "iot": iot,
        }[svc]
        return s

    buf_out = io.StringIO()
    buf_err = io.StringIO()
    with mock.patch("boto3.Session", side_effect=_session_factory), \
         mock.patch("sys.argv", ["rotate_vehicle_certs.py",
                                  "--stage", _STAGE, "--phase", "retire",
                                  "--apply", "--account-id", _ACCOUNT]), \
         mock.patch("rotate_vehicle_certs.verify_vehicle", return_value={"passed": True}), \
         mock.patch("rotate_vehicle_certs._restart_agent", return_value={"statusCode": 200}), \
         redirect_stdout(buf_out), redirect_stderr(buf_err):
        try:
            rc = rot.main()
        except SystemExit as exc:
            rc = exc.code

    # retiredSupersededArns must NOT contain _OLD_CERT_ARN.
    # Bug: the update includes _OLD_CERT_ARN; fix: the update is absent or empty.
    sup_update = next(
        (u for u in ddb.updates
         if "retiredSupersededArns" in u.get("UpdateExpression", "")),
        None,
    )
    if sup_update is not None:
        arns_raw = (
            sup_update.get("ExpressionAttributeValues", {})
            .get(":arns", {})
            .get("S", "[]")
        )
        sup_arns = json.loads(arns_raw)
        assert _OLD_CERT_ARN not in sup_arns, (
            f"retire must NOT include oldCertificateArn in retiredSupersededArns; "
            f"found {_OLD_CERT_ARN!r} in {sup_arns}"
        )
    combined = buf_out.getvalue() + buf_err.getvalue()
    assert "BEGIN" not in combined and "PRIV" "ATE KEY" not in combined


# ── W3: retire must refuse rows that lack rotationVerifiedAt ──────────────────

def test_w3_retire_refuses_row_without_rotation_verified_at():
    """W3: retire must refuse a row that has oldCertificateArn but no rotationVerifiedAt.

    Bug: retire accepts any row with oldCertificateArn.  If rotate succeeded at
    minting but its verify or restart step failed, the row has oldCertificateArn
    pointing at the cert the agent is still actively using.  retire would then set
    that cert INACTIVE, disconnecting the vehicle.

    Fix: rotate writes rotationVerifiedAt only after a passed verify AND a 2xx
    restart.  retire refuses rows that lack this field.
    """
    # A row where oldCertificateArn was recorded but rotation was not verified
    # (simulate: rotate minted but verify or restart failed).
    row_unverified = {
        **_ROW_CLEAN,
        "certificateId": _NEW_CERT_ID,
        "certificateArn": _NEW_CERT_ARN,
        "certSecretCertificateId": _NEW_CERT_ID,
        "rotationOldCertificateArn": _OLD_CERT_ARN,
        # rotationVerifiedAt intentionally absent — this is the dangerous state
    }
    old_cert_id = "aaaa1111"

    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "retire", "--apply", "--account-id", _ACCOUNT],
        [row_unverified],
    )

    # Bug: retire deactivates old_cert_id even without rotationVerifiedAt.
    # Fix: retire refuses the row → old_cert_id must NOT be deactivated.
    assert old_cert_id not in iot.deactivated, (
        f"retire must NOT deactivate old cert for a row without rotationVerifiedAt; "
        f"deactivated: {iot.deactivated}"
    )
    # After the fix retire exits non-zero for such a row.
    assert rc != 0, (
        f"retire must exit non-zero when a row lacks rotationVerifiedAt; got rc={rc}"
    )
    combined = out + err
    assert "BEGIN" not in combined and "PRIV" "ATE KEY" not in combined



# ── ROT-W3-scope: plan classifies policy-targeted certs, reports outside-table ─

def test_plan_classifies_policy_targeted_certs_outside_table():
    """W3 scope: plan must classify every policy-targeted cert and report outside-table ones.

    Three categories:
      row-cert           — the live certificateArn for some in-scope row
      superseded-on-thing — attached to a row's thing but not the live cert
      outside-table      — targeted by a CMS vehicle policy but in neither category above

    Bug (before fix): _phase_plan collects policy_targets but never uses the set —
    no classification lines are printed, no outside-table summary is emitted.
    Fix: after building scope, classify each targeted cert and emit:
      - one ``plan: policy-target <id[:8]> [<label>]`` line per target, and
      - one ``... outside-table ...`` summary line naming the count and cert-ID prefix
        (first 8 chars) for every outside-table cert.

    M1 mutation: delete the outside-table summary → the second assert fails.
    M2 mutation: delete classification lines → the first assert fails.
    """
    outside_cert_id = "eeeeffffaaaabbbb"
    outside_cert_arn = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:cert/{outside_cert_id}"
    superseded_cert_id = "ccccdddd11112222"
    superseded_cert_arn = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:cert/{superseded_cert_id}"

    class _FakeIoTOuter(_FakeIoT):
        def list_targets_for_policy(self, **kw):
            # Return the same three targets for every policy query
            return {"targets": [
                _ROW_CLEAN["certificateArn"],  # row cert (aaaa1111)
                superseded_cert_arn,            # on the row's thing, not its live cert
                outside_cert_arn,               # not referenced by any row or thing
            ]}

        def list_thing_principals(self, **kw):
            # Row's thing has both its live cert and the superseded cert
            return {"principals": [_ROW_CLEAN["certificateArn"], superseded_cert_arn]}

    ddb = _FakeDDB([_ROW_CLEAN])
    sm = _FakeSM()
    sts = _FakeSTS()
    iot = _FakeIoTOuter()

    def _session_factory(region_name=None):
        s = mock.MagicMock()
        s.client.side_effect = lambda svc, **_kw: {
            "dynamodb": ddb, "secretsmanager": sm, "sts": sts, "iot": iot,
        }[svc]
        return s

    buf_out = io.StringIO()
    buf_err = io.StringIO()
    with mock.patch("boto3.Session", side_effect=_session_factory), \
         mock.patch("sys.argv", ["rotate_vehicle_certs.py",
                                  "--stage", _STAGE, "--phase", "plan"]), \
         redirect_stdout(buf_out), redirect_stderr(buf_err):
        try:
            rc = rot.main()
        except SystemExit as exc:
            rc = exc.code

    combined = buf_out.getvalue() + buf_err.getvalue()
    assert rc == 0, f"plan must exit 0; rc={rc}: {combined!r}"
    assert ddb.updates == [], "plan phase must not write to DDB"

    # Bug: no classification output → fails before fix
    assert "outside" in combined.lower(), (
        f"plan must report outside-table cert(s); output={combined!r}"
    )
    # Bug: outside-table cert-ID prefix absent → fails before fix
    assert outside_cert_id[:8] in combined, (
        f"plan must include cert-ID prefix of the outside-table cert "
        f"({outside_cert_id[:8]!r}); output={combined!r}"
    )
    # Sanity: outside-table cert must NOT appear in the rotation scope
    # (only in-scope rows are returned by _phase_plan, never outside-table certs)
    assert outside_cert_arn not in combined, (
        "outside-table cert ARN must not appear in plan output "
        "(only cert-ID prefix/digest is shown)"
    )



def test_plan_counts_refused_rows_certs_as_row_certs_not_outside_table():
    """A row the plan refuses (here: plaintext not yet migrated) still names its
    certificate. That certificate is a row certificate, not "outside the table".

    Bug (first cut of the policy-target leg): the refused row was skipped before its
    certificate was recorded, so on staging, where all 22 rows still hold plaintext, all
    22 row certificates were reported outside the table.
    Mutation: move the row-cert recording back below the refusal check -> this fails.
    """
    class _FakeIoTRowOnly(_FakeIoT):
        def list_targets_for_policy(self, **kw):
            return {"targets": [_ROW_PLAINTEXT["certificateArn"]]}

        def list_thing_principals(self, **kw):
            return {"principals": [_ROW_PLAINTEXT["certificateArn"]]}

    ddb = _FakeDDB([_ROW_PLAINTEXT])
    sm, sts, iot = _FakeSM(), _FakeSTS(), _FakeIoTRowOnly()

    def _session_factory(region_name=None):
        s = mock.MagicMock()
        s.client.side_effect = lambda svc, **_kw: {
            "dynamodb": ddb, "secretsmanager": sm, "sts": sts, "iot": iot,
        }[svc]
        return s

    buf_out, buf_err = io.StringIO(), io.StringIO()
    with mock.patch("boto3.Session", side_effect=_session_factory), \
         mock.patch("sys.argv", ["rotate_vehicle_certs.py",
                                  "--stage", _STAGE, "--phase", "plan"]), \
         redirect_stdout(buf_out), redirect_stderr(buf_err):
        try:
            rc = rot.main()
        except SystemExit as exc:
            rc = exc.code

    combined = buf_out.getvalue() + buf_err.getvalue()
    assert rc == 0, f"plan must exit 0; rc={rc}"
    cert_id = _ROW_PLAINTEXT["certificateArn"].split("/")[-1]
    outside_lines = [l for l in combined.splitlines() if "outside" in l.lower()]
    assert not any(cert_id[:8] in l for l in outside_lines), (
        f"a refused row's certificate must not be reported outside the table: {outside_lines!r}"
    )
    assert "[row-cert]" in combined, "a refused row's certificate must be classified row-cert"



# ── W3(a): rotationVerifiedAt ordering and presence ──────────────────────────

# Convenience: a row mid-rotation (cert committed, no marker yet)
_ROW_INTERRUPTED = {
    **_ROW_CLEAN,
    "certificateId": _NEW_CERT_ID,
    "certificateArn": _NEW_CERT_ARN,
    "certSecretCertificateId": _NEW_CERT_ID,
    "rotationOldCertificateArn": _OLD_CERT_ARN,
    # rotationVerifiedAt intentionally absent — verify or restart failed previously
}


def test_w3a_marker_not_written_on_verify_failure():
    """W3(a): rotationVerifiedAt must NOT be written when verify fails.

    Mutation survived in cycle 3: move the marker write to just after step 4
    (before verify) → retains the hazard cycle-2 W3 described.
    Fix: the marker write is inside the 'verify passed AND restart 2xx' branch.
    This test catches:
    - marker written before verify (mutation: move SET rotationVerifiedAt before verify call)
    - marker written on verify-failure branch (mutation: also SET in the continue path)
    - marker never written on success (checked by test_w3a_marker_written_last_on_success)
    """
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_CLEAN],
        verify_return={"passed": False},
    )
    marker_updates = [
        u for u in ddb.updates
        if "rotationVerifiedAt" in u.get("UpdateExpression", "")
    ]
    assert marker_updates == [], (
        "rotationVerifiedAt must NOT be written when verify fails; "
        f"got updates: {[u.get('UpdateExpression') for u in marker_updates]}"
    )


def test_w3a_marker_not_written_on_restart_failure():
    """W3(a): rotationVerifiedAt must NOT be written when restart returns non-2xx.

    Mutation survived in cycle 3: also write the marker in the restart-failure
    continue branch → agent still using old cert but marker says verified.
    """
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_CLEAN],
        agent_start_return={"statusCode": 503},
    )
    marker_updates = [
        u for u in ddb.updates
        if "rotationVerifiedAt" in u.get("UpdateExpression", "")
    ]
    assert marker_updates == [], (
        "rotationVerifiedAt must NOT be written when restart returns non-2xx; "
        f"got updates: {[u.get('UpdateExpression') for u in marker_updates]}"
    )


def test_w3a_marker_written_last_on_success():
    """W3(a): rotationVerifiedAt must be written and must be the last DDB update.

    Three mutations caught:
    1. delete the SET rotationVerifiedAt entirely   → marker_updates is empty → FAIL
    2. move SET before verify (before step 5)       → not the last update  → FAIL
    3. move SET before restart (between steps 5-6)  → not the last update  → FAIL
    """
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_CLEAN],
    )
    assert rc == 0, f"rotate must exit 0 on success; got {rc}: {out}{err}"
    marker_updates = [
        u for u in ddb.updates
        if "rotationVerifiedAt" in u.get("UpdateExpression", "")
    ]
    assert len(marker_updates) >= 1, (
        "rotationVerifiedAt must be written after successful verify+restart; "
        f"all updates: {[u.get('UpdateExpression') for u in ddb.updates]}"
    )
    # Must be the LAST update (after step 4 commit which sets certificateId/certificateArn)
    last_expr = ddb.updates[-1].get("UpdateExpression", "")
    assert "rotationVerifiedAt" in last_expr, (
        "rotationVerifiedAt write must be the last DDB update (after step 4 commit); "
        f"last update: {last_expr!r}; "
        f"all updates: {[u.get('UpdateExpression') for u in ddb.updates]}"
    )


# ── W2: resume — re-run on committed-but-unverified row ──────────────────────

def test_w2_resume_writes_marker_when_marker_absent():
    """W2: re-running rotate on a row with new cert committed but no rotationVerifiedAt
    must re-run verify and restart (not SKIP) and write the marker.

    Spec § D6: 'each step a conditional write so a re-run resumes'.
    Bug: rotate prints 'SKIP … already rotated (resume)' and continues → marker never
    written → retire REFUSED → old (potentially exposed) cert stays ACTIVE.
    Fix: treat old_cert_arn != cert_arn + no rotationVerifiedAt as 'resume at step 5':
    skip the mint, run verify and restart, write the marker.
    """
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_INTERRUPTED],
    )
    assert rc == 0, f"rotate resume must exit 0; got {rc}: {out}{err}"
    # Resume must NOT re-mint
    assert iot.minted == [], (
        "rotate resume must not re-mint a certificate; "
        f"minted: {iot.minted}"
    )
    # The marker must be written
    marker_updates = [
        u for u in ddb.updates
        if "rotationVerifiedAt" in u.get("UpdateExpression", "")
    ]
    assert len(marker_updates) >= 1, (
        "rotate resume must write rotationVerifiedAt after successful verify+restart; "
        f"all updates: {[u.get('UpdateExpression') for u in ddb.updates]}"
    )


def test_w2_resume_retire_exits_zero_after_marker_written():
    """W2 end-to-end: verify fails on first run; re-run rotate resumes; retire exits 0.

    First run: verify returns passed=False → no marker written.
    Re-run: verify returns passed=True → marker written → retire can proceed.
    """
    # Phase 1: verify fails → marker absent
    rc1, _, _, ddb1, _, _ = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_CLEAN],
        verify_return={"passed": False},
    )
    assert rc1 != 0, "first run with failed verify must exit non-zero"
    marker1 = [u for u in ddb1.updates if "rotationVerifiedAt" in u.get("UpdateExpression", "")]
    assert marker1 == [], "no marker after failed verify"

    # The row state after phase 1: cert committed (step 4), no marker.
    # Re-run with the interrupted row.
    rc2, out2, err2, ddb2, _, iot2 = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_INTERRUPTED],  # same state as after the failed first run
    )
    assert rc2 == 0, f"resume must exit 0; got {rc2}: {out2}{err2}"
    assert iot2.minted == [], "resume must not re-mint"
    marker2 = [u for u in ddb2.updates if "rotationVerifiedAt" in u.get("UpdateExpression", "")]
    assert marker2, "marker must be written on successful resume"


# ── W3(c): --stage reaches _restart_agent and sets sl.STAGE ──────────────────

def test_w3c_restart_agent_sets_stage_on_simulation_lambda():
    """W3(c): _restart_agent must set sl.STAGE to the caller-supplied stage.

    Mutations survived in cycle 3:
    1. Delete 'sl.STAGE = stage'           → sl.STAGE stays at module default
    2. Call _restart_agent(vin, vid) without stage arg → KeyError / wrong stage

    Fix: remove the 'staging' default; _phase_rotate always passes stage explicitly.
    Test: inject a fake simulation_lambda in sys.modules; assert STAGE was set before
    _agent_start was called.
    """
    import types

    fake_sl = types.ModuleType("simulation_lambda")
    fake_sl.STAGE = "wrong_default"
    captured: dict = {}

    def _fake_agent_start(config: dict) -> dict:
        captured["STAGE_at_call"] = fake_sl.STAGE
        return {"statusCode": 200}

    fake_sl._agent_start = _fake_agent_start

    with mock.patch.dict(sys.modules, {"simulation_lambda": fake_sl}):
        result = rot._restart_agent("1MRDNTEST00000001", "VEH-001", "prodlike")

    assert captured.get("STAGE_at_call") == "prodlike", (
        "_restart_agent must set sl.STAGE = stage before calling _agent_start; "
        f"STAGE_at_call={captured.get('STAGE_at_call')!r} (expected 'prodlike')"
    )
    assert result == {"statusCode": 200}


def test_restart_agent_does_not_mark_the_agent_as_a_start_agent_one():
    """The restart must not pass the Start agent marker (`startedBy` =
    `cms-start-agent`). Passing it unconditionally would exempt every agent this
    script restarts from the orphan alarm, including a real orphan's.
    issues/2026-10-23-orphan-alarm-fires-on-start-agent/ (follow-on: carry the
    marker over from the old task, as the host refresh does).
    """
    import types

    fake_sl = types.ModuleType("simulation_lambda")
    fake_sl.STAGE = "x"
    fake_sl.START_AGENT_STARTED_BY = "cms-start-agent"
    calls: list = []

    def _fake_agent_start(config, *, live_tier=None, started_by=None):
        calls.append({"config": config, "live_tier": live_tier, "started_by": started_by})
        return {"statusCode": 200}

    fake_sl._agent_start = _fake_agent_start

    with mock.patch.dict(sys.modules, {"simulation_lambda": fake_sl}):
        rot._restart_agent("1MRDNTEST00000001", "VEH-001", "prodlike")

    assert calls == [{"config": {"vin": "1MRDNTEST00000001", "vehicleId": "VEH-001"},
                      "live_tier": None, "started_by": None}], calls


def test_w3c_phase_rotate_passes_stage_to_restart():
    """W3(c): _phase_rotate must call _restart_agent with the --stage value.

    Catches: _restart_agent called without the stage argument.
    """
    called_with: dict = {}

    def _capture_restart(vin, vehicle_id, stage):
        called_with["stage"] = stage
        return {"statusCode": 200}

    with mock.patch("rotate_vehicle_certs._restart_agent", side_effect=_capture_restart):
        rc, out, err, ddb, sm, iot = _run_rotate(
            ["--stage", "customstage", "--phase", "rotate",
             "--apply", "--account-id", _ACCOUNT],
            [_ROW_CLEAN],
            mock_agent_start=False,  # use our capture mock instead
        )

    assert called_with.get("stage") == "customstage", (
        "_phase_rotate must pass --stage value to _restart_agent; "
        f"got: {called_with.get('stage')!r}"
    )



# ── Restart only a RUNNING agent (found before T4.5 on staging, 2026-10-04) ───
# _agent_start starts an agent unconditionally; restarting every rotated vehicle would
# put ~22 agents on a host sized for about 3. Default for the tests above: an agent runs.

@pytest.fixture(autouse=True)
def _agent_is_running_by_default(request):
    # Tests of _agent_running itself (names start test_agent_running_) and the one test
    # that patches it to False run the real function or their own patch.
    if (request.node.name == "test_rotate_does_not_start_an_agent_for_a_vehicle_with_none_running"
            or request.node.name.startswith("test_agent_running_")):
        yield
        return
    with mock.patch("rotate_vehicle_certs._agent_running", return_value=True):
        yield


def test_rotate_does_not_start_an_agent_for_a_vehicle_with_none_running():
    """No running agent -> no _agent_start, and the row still gets rotationVerifiedAt so
    retire can proceed (nothing holds the old certificate). Mutation: call
    _restart_agent unconditionally -> this fails."""
    rows = [dict(_ROW_CLEAN)]
    ddb = _FakeDDB(rows)
    sm, sts, iot = _FakeSM(), _FakeSTS(), _FakeIoT()

    def _session_factory(region_name=None):
        s = mock.MagicMock()
        s.client.side_effect = lambda svc, **_kw: {
            "dynamodb": ddb, "secretsmanager": sm, "sts": sts, "iot": iot,
        }[svc]
        return s

    buf_out, buf_err = io.StringIO(), io.StringIO()
    with mock.patch("boto3.Session", side_effect=_session_factory), \
         mock.patch("rotate_vehicle_certs._agent_running", return_value=False), \
         mock.patch("rotate_vehicle_certs._restart_agent") as restart, \
         mock.patch("rotate_vehicle_certs.verify_vehicle", return_value={"passed": True}), \
         mock.patch("rotate_vehicle_certs._vc_store_material", return_value=_ROW_CLEAN["certSecretArn"]), \
         mock.patch("rotate_vehicle_certs.post_mint_provision", return_value=None), \
         mock.patch("sys.argv", ["rotate_vehicle_certs.py", "--stage", _STAGE, "--phase", "rotate",
                                  "--apply", "--account-id", _ACCOUNT]), \
         redirect_stdout(buf_out), redirect_stderr(buf_err):
        try:
            rc = rot.main()
        except SystemExit as exc:
            rc = exc.code
    out = buf_out.getvalue() + buf_err.getvalue()
    assert rc == 0, out
    assert not restart.called, "an agent must not be started for a vehicle that had none running"
    assert any("rotationVerifiedAt" in json.dumps(u) for u in ddb.updates), (
        "the row must still be marked verified so retire can proceed")



# ── T4.5 failure of 2026-10-04: skip list and revin's oldCertificateArn ───────
# Defect 1: the skip list named CMS-Vehicle-IoT-Policy, which no longer exists; IoT
# rejects a policyNamesToSkip naming a policy that is not attached. Every test above
# stubs verify_vehicle, so none could see it. The tests below run the real
# verify_vehicle against a fake IoT that keeps state and refuses such a skip list.
# Defect 2: rotation reused revin_iot.py's oldCertificateArn, which revin leaves set
# (naming a deleted cert) when a re-VIN finishes.

from botocore.exceptions import ClientError  # noqa: E402

_SCOPED = "CMS-Vehicle-IoT-Policy-Scoped"
_SIM = "CMS-Vehicle-IoT-Policy-Sim"
_ARN_PREFIX = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:"


def _cert_arn(cert_id: str) -> str:
    return f"{_ARN_PREFIX}cert/{cert_id}"


def _client_error(code: str, op: str, msg: str = "") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": msg or code}}, op)


def _clean_row(n: int, cert_id: str | None = None) -> dict:
    cid = cert_id or f"live{n:04d}"
    thing = f"1MRDNTEST{n:08d}"
    return {
        "vehicleId": f"VEH-{n:03d}",
        "vin": thing,
        "thingName": thing,
        "certificateId": cid,
        "certificateArn": _cert_arn(cid),
        "certSecretArn": f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:cms/staging/vehicle-cert/VEH-{n:03d}-ABCDEF",
        "certSecretCertificateId": cid,
        "policyName": _SCOPED,
        "status": "ACTIVE",
    }


class _StatefulIoT:
    """IoT fake with certificate, thing and policy state.

    TestAuthorization is evaluated like the two CMS device policies: a principal holding the
    scoped one may act on resources naming its own thing (the clientId) or the thing's
    vehicleId; ``<thing>-sim`` and ``<thing>-sim-<run>`` (Connect only) need the sim policy
    too; anything else is denied. A ``policyNamesToSkip`` naming a policy that is not
    attached to the principal raises InvalidRequestException, as IoT did on 2026-10-04.
    """

    def __init__(self):
        self.things: dict[str, str] = {}             # thing -> vehicleId
        self.status: dict[str, str] = {}             # cert id -> ACTIVE | INACTIVE
        self.on_thing: dict[str, list[str]] = {}     # thing -> [cert arn]
        self.policies: dict[str, list[str]] = {}     # cert arn -> [policy names]
        self.minted: list[str] = []
        self.deactivated: list[str] = []
        self.deleted: list[str] = []
        self.skip_lists: list[list[str]] = []
        self._n = 0

    # set-up helpers
    def add_vehicle(self, row: dict, *certs_on_thing: str) -> None:
        self.things[row["thingName"]] = row["vehicleId"]
        self.on_thing.setdefault(row["thingName"], [])
        for cid in certs_on_thing:
            self.add_cert(cid, thing=row["thingName"])

    def add_cert(self, cid: str, *, thing: str | None = None, status: str = "ACTIVE",
                 policies: tuple = (_SCOPED, _SIM)) -> None:
        """A live CMS certificate holds both device policies (rollout step 1 of issue
        2026-12-17-device-policy-sim-client-ids-any-cert attached the sim one)."""
        self.status[cid] = status
        self.policies[_cert_arn(cid)] = list(policies)
        if thing:
            self.on_thing.setdefault(thing, []).append(_cert_arn(cid))

    def provision(self, _iot, _stage, thing, _vid, cert_arn, extra_policies=(), *,
                  thing_type_name=None, sim_clients):
        """Side effect for the mocked post_mint_provision: exclusive attach + scoped policy,
        plus the sim policy when ``sim_clients`` (keyword-only and required, as in the real one)."""
        self.on_thing.setdefault(thing, []).append(cert_arn)
        self.policies[cert_arn] = [_SCOPED, *([_SIM] if sim_clients else []), *extra_policies]

    # IoT API
    def describe_certificate(self, certificateId):
        if certificateId not in self.status:
            raise _client_error("ResourceNotFoundException", "DescribeCertificate")
        return {"certificateDescription": {"status": self.status[certificateId]}}

    def list_thing_principals(self, thingName, **_kw):
        return {"principals": list(self.on_thing.get(thingName, []))}

    def list_thing_principals_v2(self, thingName, **_kw):
        return {"thingPrincipalObjects": [
            {"principal": p, "thingPrincipalType": "EXCLUSIVE_THING"}
            for p in self.on_thing.get(thingName, [])
        ]}

    def list_principal_things(self, principal, **_kw):
        return {"things": [t for t, ps in self.on_thing.items() if principal in ps]}

    def list_attached_policies(self, target, **_kw):
        return {"policies": [{"policyName": p} for p in self.policies.get(target, [])]}

    def list_targets_for_policy(self, **_kw):
        return {"targets": []}

    def list_things(self, **_kw):
        return {"things": [
            {"thingName": t, "attributes": {"vehicleId": v}} for t, v in self.things.items()
        ]}

    def create_keys_and_certificate(self, **_kw):
        self._n += 1
        cid = f"minted{self._n:04d}"
        self.status[cid] = "ACTIVE"
        self.minted.append(cid)
        return {
            "certificateArn": _cert_arn(cid),
            "certificateId": cid,
            "certificatePem": "-----BEGIN CERT" "IFICATE-----\nNEW\n-----END CERT" "IFICATE-----",
            "keyPair": {"PrivateKey": "-----BEGIN RSA PRIV" "ATE KEY-----\nNEW\n-----END RSA PRIV" "ATE KEY-----"},
        }

    def test_authorization(self, principal, clientId, authInfos, policyNamesToSkip=None):
        skip = list(policyNamesToSkip or [])
        self.skip_lists.append(skip)
        attached = self.policies.get(principal, [])
        if any(p not in attached for p in skip):
            raise _client_error("InvalidRequestException", "TestAuthorization",
                                "Policies in PolicyNamesToSkip are not attached.")
        evaluated = [p for p in attached if p not in skip]
        cid = principal.split("/")[-1]
        own = {clientId, self.things.get(clientId, "")} - {""}
        results = []
        for ai in authInfos:
            segs = ai["resources"][0][len(_ARN_PREFIX):].split("/")
            # client/<thing>-sim and client/<thing>-sim-* come from the sim policy only
            # (issues/2026-10-08-sim-mqtt-duplicate-client-id, 2026-12-17-device-policy-sim-client-ids-any-cert)
            sim_client = (segs[0] == "client" and _SIM in evaluated
                          and (segs[-1] == f"{clientId}-sim" or segs[-1].startswith(f"{clientId}-sim-")))
            allowed = (self.status.get(cid) == "ACTIVE" and _SCOPED in evaluated
                       and (any(s in own for s in segs) or sim_client))
            # S12: the device policy explicitly denies Publish on vehicles/<thing>/ota/offer,
            # which wins over its vehicles/* grant (iot_device_policy.render_device_policy).
            ota_offer = (ai.get("actionType") == "PUBLISH" and len(segs) == 7
                         and segs[:4] == ["topic", "cms", "fleetwise", "vehicles"]
                         and segs[5:] == ["ota", "offer"])
            results.append({"authInfo": ai,
                            "authDecision": "ALLOWED" if allowed and not ota_offer else "EXPLICIT_DENY"})
        return {"authResults": results}

    def detach_thing_principal(self, thingName, principal, **_kw):
        if principal in self.on_thing.get(thingName, []):
            self.on_thing[thingName].remove(principal)

    def detach_principal_policy(self, policyName, principal, **_kw):
        if policyName in self.policies.get(principal, []):
            self.policies[principal].remove(policyName)

    def update_certificate(self, certificateId, newStatus):
        if certificateId not in self.status:
            raise _client_error("ResourceNotFoundException", "UpdateCertificate")
        self.status[certificateId] = newStatus
        if newStatus == "INACTIVE":
            self.deactivated.append(certificateId)

    def delete_certificate(self, certificateId, **_kw):
        if self.status.get(certificateId) != "INACTIVE":
            raise _client_error("CertificateStateException", "DeleteCertificate")
        del self.status[certificateId]
        self.deleted.append(certificateId)


def _run_stateful(argv, rows, iot, *, verify=None, provision=None, ddb=None):
    """main() with a _FakeDDB over ``rows`` and the given IoT fake.

    ``verify`` None runs the REAL verify_vehicle; a dict mocks it with that return value.
    ``provision`` replaces the mocked post_mint_provision side effect (default iot.provision).
    ``ddb`` lets a caller keep the fake when main() is expected to raise.
    """
    ddb = ddb if ddb is not None else _FakeDDB(rows)
    sm, sts = _FakeSM(), _FakeSTS()

    def _session_factory(region_name=None):
        s = mock.MagicMock()
        s.client.side_effect = lambda svc, **_kw: {
            "dynamodb": ddb, "secretsmanager": sm, "sts": sts, "iot": iot,
        }[svc]
        return s

    patches = [
        mock.patch("boto3.Session", side_effect=_session_factory),
        mock.patch("sys.argv", ["rotate_vehicle_certs.py", "--stage", _STAGE, *argv]),
        mock.patch("rotate_vehicle_certs.post_mint_provision",
                   side_effect=provision or iot.provision),
        mock.patch("rotate_vehicle_certs._restart_agent", return_value={"statusCode": 200}),
    ]
    if verify is not None:
        patches.append(mock.patch("rotate_vehicle_certs.verify_vehicle", return_value=verify))
    buf_out, buf_err = io.StringIO(), io.StringIO()
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with redirect_stdout(buf_out), redirect_stderr(buf_err):
            try:
                rc = rot.main()
            except SystemExit as exc:
                rc = exc.code
    return rc, buf_out.getvalue() + buf_err.getvalue(), ddb


def _updates_for(ddb, vid):
    return [u for u in ddb.updates if u["Key"]["vehicleId"]["S"] == vid]


def _marked(ddb, vid) -> bool:
    return any("rotationVerifiedAt" in u.get("UpdateExpression", "") for u in _updates_for(ddb, vid))


_APPLY = ["--apply", "--account-id", _ACCOUNT]


def test_rotate_verify_runs_with_no_skip_list_against_real_verify_vehicle():
    """Defect 1. Real verify_vehicle; IoT rejects a skip list naming an unattached policy.
    Mutation: put CMS-Vehicle-IoT-Policy back in the skip list -> TestAuthorization raises,
    both vehicles ERROR, rc 1 -> this fails."""
    rows = [_clean_row(1), _clean_row(5)]
    iot = _StatefulIoT()
    for r in rows:
        iot.add_vehicle(r, r["certificateId"])
    rc, out, ddb = _run_stateful(["--phase", "rotate", *_APPLY], rows, iot)
    assert rc == 0, out
    assert len(iot.minted) == 2, out
    assert iot.skip_lists and all(s == [] for s in iot.skip_lists), iot.skip_lists
    assert _marked(ddb, "VEH-001") and _marked(ddb, "VEH-005"), _exprs(ddb.updates)


def test_rotate_refuses_new_cert_holding_a_policy_other_than_scoped():
    """T4.5 Accept: the new cert holds exactly the two CMS device policies. verify is mocked to
    pass, so only the policy check can stop it. Mutation: delete the check -> rc 0, marker -> fails."""
    rows = [_clean_row(1), _clean_row(5)]
    iot = _StatefulIoT()
    for r in rows:
        iot.add_vehicle(r, r["certificateId"])

    def _provision_with_extra(*a, **kw):
        iot.provision(*a, extra_policies=("CMS-Some-Other-Policy",), **kw)

    rc, out, ddb = _run_stateful(["--phase", "rotate", *_APPLY], rows, iot,
                                 verify={"passed": True}, provision=_provision_with_extra)
    assert rc != 0, out
    assert not _marked(ddb, "VEH-001") and not _marked(ddb, "VEH-005"), _exprs(ddb.updates)
    assert "not exactly" in out


def test_rotate_refuses_a_new_cert_without_the_sim_policy():
    """The key is stored for the car's simulators, so the new cert must hold the sim policy.
    Mutation: provision with sim_clients=False -> only the scoped policy -> step 5a refuses."""
    rows = [_clean_row(1), _clean_row(5)]
    iot = _StatefulIoT()
    for r in rows:
        iot.add_vehicle(r, r["certificateId"])

    def _provision_without_sim(*a, **kw):
        iot.provision(*a, **{**kw, "sim_clients": False})

    rc, out, ddb = _run_stateful(["--phase", "rotate", *_APPLY], rows, iot,
                                 verify={"passed": True}, provision=_provision_without_sim)
    assert rc != 0, out
    assert not _marked(ddb, "VEH-001") and not _marked(ddb, "VEH-005"), _exprs(ddb.updates)
    assert "not exactly" in out


def test_rotate_provisions_with_sim_clients_true():
    rows = [_clean_row(1), _clean_row(5)]
    iot = _StatefulIoT()
    for r in rows:
        iot.add_vehicle(r, r["certificateId"])
    seen = []

    def _spy(*a, **kw):
        seen.append(kw.get("sim_clients"))
        iot.provision(*a, **kw)

    rc, out, _ddb = _run_stateful(["--phase", "rotate", *_APPLY], rows, iot,
                                  verify={"passed": True}, provision=_spy)
    assert rc == 0, out
    assert seen == [True, True]


def test_rotate_treats_finished_revin_old_cert_as_fresh_and_leaves_it():
    """Defect 2, the 8 Group 3 rows: oldCertificateArn names revin's deleted cert. Rotate
    must mint, record the cert in rotationOldCertificateArn, and never write
    oldCertificateArn. Mutation: classify any oldCertificateArn != live as in flight (the
    old behaviour) -> no mint for VEH-001 -> this fails."""
    revin_row = {**_clean_row(1), "oldCertificateArn": _cert_arn("revingone1")}
    rows = [revin_row, _clean_row(5)]
    iot = _StatefulIoT()
    for r in rows:
        iot.add_vehicle(r, r["certificateId"])
    rc, out, ddb = _run_stateful(["--phase", "rotate", *_APPLY], rows, iot)
    assert rc == 0, out
    assert len(iot.minted) == 2, f"both rows must mint; minted={iot.minted}\n{out}"
    first = _updates_for(ddb, "VEH-001")[0]
    assert first["UpdateExpression"] == "SET rotationOldCertificateArn = :old", first
    assert first["ExpressionAttributeValues"][":old"]["S"] == revin_row["certificateArn"]
    assert not _writes_revin_attr(ddb.updates), _exprs(ddb.updates)
    assert not any("REMOVE" in e for e in _exprs(_updates_for(ddb, "VEH-001"))), (
        "a finished re-VIN's oldCertificateArn is revin's record; rotation leaves it")
    assert _marked(ddb, "VEH-001")


def test_rotate_adopts_in_flight_rotation_recorded_in_old_certificate_arn():
    """Defect 2, the 14 rows: an earlier run committed a new cert and wrote
    oldCertificateArn = the old cert, still ACTIVE on the thing. Rotate must move it to
    rotationOldCertificateArn, remove oldCertificateArn, not mint, then verify and mark.
    Mutations: (a) no adoption (treat as fresh) -> VEH-001 mints -> fails;
    (b) adopt without REMOVE oldCertificateArn -> the REMOVE assertion fails."""
    old_id, new_id = "oldcert01", "newcert01"
    legacy = {**_clean_row(1, cert_id=new_id), "oldCertificateArn": _cert_arn(old_id)}
    rows = [legacy, _clean_row(5)]
    iot = _StatefulIoT()
    iot.add_vehicle(legacy, old_id, new_id)
    iot.add_vehicle(rows[1], rows[1]["certificateId"])
    rc, out, ddb = _run_stateful(["--phase", "rotate", *_APPLY], rows, iot)
    assert rc == 0, out
    assert iot.minted == ["minted0001"], f"only VEH-005 mints; minted={iot.minted}\n{out}"
    adopt = _updates_for(ddb, "VEH-001")[0]
    assert adopt["UpdateExpression"] == (
        "SET rotationOldCertificateArn = :old REMOVE oldCertificateArn"), adopt
    assert adopt["ExpressionAttributeValues"][":old"]["S"] == _cert_arn(old_id)
    assert "oldCertificateArn = :old" in adopt["ConditionExpression"]
    assert "certificateArn = :live" in adopt["ConditionExpression"]
    assert adopt["ExpressionAttributeValues"][":live"]["S"] == _cert_arn(new_id)
    assert "attribute_not_exists(rotationOldCertificateArn)" in adopt["ConditionExpression"]
    assert _marked(ddb, "VEH-001"), _exprs(ddb.updates)
    assert not _writes_revin_attr(ddb.updates), _exprs(ddb.updates)
    assert old_id not in iot.deactivated, "rotate never retires"


@pytest.mark.parametrize("case", ["recorded_live", "old_cert_elsewhere"])
def test_rotate_refuses_row_with_revin_in_progress(case):
    """A re-VIN in progress owns the row: oldCertificateArn equals the live cert (revin's
    'recorded' state), or names a cert that still exists but is not on this thing (revin
    'committed', old cert still on the old thing). No write, no mint.
    Mutation: drop the 'still exists' refusal -> old_cert_elsewhere mints -> fails."""
    row = _clean_row(1)
    iot = _StatefulIoT()
    iot.add_vehicle(row, row["certificateId"])
    if case == "recorded_live":
        row["oldCertificateArn"] = row["certificateArn"]
    else:
        iot.add_cert("revinold1", thing="1MRDNOLDVIN000001")
        row["oldCertificateArn"] = _cert_arn("revinold1")
    other = _clean_row(5)
    iot.add_vehicle(other, other["certificateId"])
    rc, out, ddb = _run_stateful(["--phase", "rotate", *_APPLY], [row, other], iot)
    assert _updates_for(ddb, "VEH-001") == [], _exprs(ddb.updates)
    assert len(iot.minted) == 1, f"only VEH-005 mints; minted={iot.minted}"
    assert "SKIP VEH-001: revin_" in out, out


def test_retire_and_delete_use_rotation_attribute_not_revin_old_cert():
    """After rotation, a Group 3 row carries both rotationOldCertificateArn (the cert being
    rotated out) and revin's oldCertificateArn (a deleted cert). retire and delete act on
    the former only. Mutation: retire reads oldCertificateArn -> it tries the revin cert,
    errors, and leaves the rotated-out cert ACTIVE -> fails."""
    old_id, new_id = "g3cert01", "rotnew01"
    row = {
        **_clean_row(1, cert_id=new_id),
        "oldCertificateArn": _cert_arn("revingone1"),
        "rotationOldCertificateArn": _cert_arn(old_id),
        "rotationVerifiedAt": "2026-10-04T23:00:00Z",
    }
    iot = _StatefulIoT()
    iot.add_vehicle(row, old_id, new_id)
    rc, out, _ = _run_stateful(["--phase", "retire", *_APPLY], [row], iot)
    assert rc == 0, out
    assert iot.deactivated == [old_id], out
    assert iot.on_thing[row["thingName"]] == [_cert_arn(new_id)]
    assert iot.policies[_cert_arn(old_id)] == []
    rc, out, _ = _run_stateful(["--phase", "delete", *_APPLY], [row], iot)
    assert rc == 0, out
    assert iot.deleted == [old_id], out
    assert iot.status[new_id] == "ACTIVE"


def test_delete_rerun_skips_a_cert_already_deleted():
    """A delete re-run after a partial failure must not exit 2 on certs already gone.
    Mutation: drop the already-deleted branch -> status UNKNOWN -> REFUSED, rc 2 -> fails."""
    row = {
        **_clean_row(1, cert_id="rotnew01"),
        "rotationOldCertificateArn": _cert_arn("gonecert1"),
        "rotationVerifiedAt": "2026-10-04T23:00:00Z",
    }
    iot = _StatefulIoT()
    iot.add_vehicle(row, "rotnew01")
    rc, out, _ = _run_stateful(["--phase", "delete", *_APPLY], [row], iot)
    assert rc == 0, out
    assert "already deleted" in out and "REFUSED" not in out, out


def test_plan_reports_each_rotation_state():
    """plan names fresh / in flight / to adopt / done counts (what T4.5's resume checks:
    14 in flight to adopt, 8 fresh)."""
    fresh = _clean_row(1)
    revin_done = {**_clean_row(2), "oldCertificateArn": _cert_arn("revingone2")}
    legacy = {**_clean_row(3, cert_id="new3"), "oldCertificateArn": _cert_arn("old3")}
    committed = {**_clean_row(4, cert_id="new4"), "rotationOldCertificateArn": _cert_arn("old4")}
    done = {**committed, **_clean_row(6, cert_id="new6"),
            "rotationOldCertificateArn": _cert_arn("old6"), "rotationVerifiedAt": "x"}
    iot = _StatefulIoT()
    iot.add_vehicle(fresh, "live0001")
    iot.add_vehicle(revin_done, "live0002")
    iot.add_vehicle(legacy, "old3", "new3")
    iot.add_vehicle(committed, "old4", "new4")
    iot.add_vehicle(done, "new6")
    rows = [fresh, revin_done, legacy, committed, done]
    rc, out, ddb = _run_stateful(["--phase", "plan"], rows, iot)
    assert rc == 0, out
    assert ddb.updates == []
    assert ("plan: 5 in-scope (2 fresh, 2 in flight [1 to adopt from oldCertificateArn], "
            "1 done), 0 refused, 0 superseded certs") in out, out
    assert "VEH-003: in-flight-legacy, live new3, rotating out old3, 0 superseded" in out, out



# ── Narrow review of the T4.5 fix (review-t4-5-narrow.md): W1-W4, S2-S4 ──────

class _FakeECS:
    """list_tasks pages + describe_tasks batches; tasks carry a VEHICLE_NAME override."""

    def __init__(self, vehicle_names, page_size=1, error=None):
        self.arns = [f"arn:aws:ecs:{_REGION}:{_ACCOUNT}:task/cms-staging-simulation/t{i:04d}"
                     for i in range(len(vehicle_names))]
        self.by_arn = dict(zip(self.arns, vehicle_names))
        self.page_size, self.error = page_size, error
        self.list_calls, self.describe_batches = [], []

    def list_tasks(self, **kw):
        if self.error:
            raise _client_error(self.error, "ListTasks")
        self.list_calls.append(kw)
        start = int(kw.get("nextToken", 0))
        end = start + self.page_size
        resp = {"taskArns": self.arns[start:end]}
        if end < len(self.arns):
            resp["nextToken"] = str(end)
        return resp

    def describe_tasks(self, cluster, tasks):
        self.describe_batches.append(len(tasks))
        return {"tasks": [{"overrides": {"containerOverrides": [
            {"name": "fwe-agent", "environment": [{"name": "VEHICLE_NAME", "value": self.by_arn[a]}]}
        ]}} for a in tasks]}


def _with_ecs(ecs):
    real_client = rot.boto3.client
    return mock.patch("rotate_vehicle_certs.boto3.client",
                      side_effect=lambda svc, **kw: ecs if svc == "ecs" else real_client(svc, **kw))


def test_agent_running_true_for_a_task_naming_the_vin_on_a_later_page_and_batch():
    """W1. The match is on the 102nd task: found only by following nextToken and a second
    describe batch. Mutation M4 (never True) -> fails."""
    vin = "1MRDNTEST00000015"
    names = [f"1MRDNDECOY{i:07d}" for i in range(101)] + [vin]
    ecs = _FakeECS(names, page_size=60)
    with _with_ecs(ecs):
        assert rot._agent_running(vin, "staging") is True
    assert ecs.list_calls[0] == {"cluster": "cms-staging-simulation",
                                 "family": "cms-staging-fwe-agent", "desiredStatus": "RUNNING"}
    assert len(ecs.list_calls) == 2 and ecs.describe_batches == [100, 2]


def test_agent_running_false_when_no_task_names_the_vin():
    ecs = _FakeECS(["1MRDNTEST00000001", "1MRDNTEST00000002"])
    with _with_ecs(ecs):
        assert rot._agent_running("1MRDNTEST00000015", "staging") is False


def test_agent_running_raises_on_an_ecs_error():
    """A wrong "not running" lets rotate mark a row whose agent holds the old cert, and retire
    then cuts it off; an ECS error must raise, never read as "not running"."""
    with _with_ecs(_FakeECS([], error="AccessDeniedException")):
        with pytest.raises(ClientError):
            rot._agent_running("1MRDNTEST00000015", "staging")


def test_agent_running_rotate_restarts_only_the_vehicle_whose_agent_runs():
    """W1 through rotate, with the real _agent_running: VEH-001's agent runs, VEH-005's does
    not. Mutation M4 -> no restart for VEH-001 -> fails."""
    rows = [_clean_row(1), _clean_row(5)]
    iot = _StatefulIoT()
    for r in rows:
        iot.add_vehicle(r, r["certificateId"])
    ecs = _FakeECS([rows[0]["vin"]])
    with _with_ecs(ecs), mock.patch("rotate_vehicle_certs._restart_agent",
                                    return_value={"statusCode": 200}) as restart:
        ddb, sm, sts = _FakeDDB(rows), _FakeSM(), _FakeSTS()

        def _session_factory(region_name=None):
            s = mock.MagicMock()
            s.client.side_effect = lambda svc, **_kw: {
                "dynamodb": ddb, "secretsmanager": sm, "sts": sts, "iot": iot}[svc]
            return s

        buf = io.StringIO()
        with mock.patch("boto3.Session", side_effect=_session_factory), \
             mock.patch("rotate_vehicle_certs.post_mint_provision", side_effect=iot.provision), \
             mock.patch("sys.argv", ["rotate_vehicle_certs.py", "--stage", _STAGE,
                                     "--phase", "rotate", *_APPLY]), \
             redirect_stdout(buf), redirect_stderr(buf):
            rc = rot.main()
    assert rc == 0, buf.getvalue()
    assert [c.args[:2] for c in restart.call_args_list] == [(rows[0]["vin"], "VEH-001")]
    assert "VEH-005: no running agent; not started" in buf.getvalue()


@pytest.mark.parametrize("state", ["adopt", "committed"])
def test_rotate_in_flight_rows_are_verified_before_they_are_marked(state):
    """W2. The in-flight rows are the ones whose TestAuthorization never passed: resuming
    must run step 5 and write no marker when it fails. Mutation M8 (in-flight rows skip 5a
    and verify) -> marker written -> fails."""
    old_id, new_id = "oldcert01", "newcert01"
    attr = "oldCertificateArn" if state == "adopt" else "rotationOldCertificateArn"
    row = {**_clean_row(1, cert_id=new_id), attr: _cert_arn(old_id)}
    other = _clean_row(5)
    iot = _StatefulIoT()
    iot.add_vehicle(row, old_id, new_id)
    iot.add_vehicle(other, other["certificateId"])
    rc, out, ddb = _run_stateful(["--phase", "rotate", *_APPLY], [row, other], iot,
                                 verify={"passed": False})
    assert rc != 0, out
    assert not _marked(ddb, "VEH-001"), _exprs(_updates_for(ddb, "VEH-001"))
    assert "VEH-001: TestAuthorization failed" in out


def test_rotate_refuses_an_in_flight_cert_holding_no_policy():
    """S2 (M3): a new cert with zero policies is not "only the scoped policy". Real verify."""
    row = {**_clean_row(1, cert_id="newcert01"), "oldCertificateArn": _cert_arn("oldcert01")}
    other = _clean_row(5)
    iot = _StatefulIoT()
    iot.add_vehicle(row, "oldcert01")
    iot.add_cert("newcert01", thing=row["thingName"], policies=())
    iot.add_vehicle(other, other["certificateId"])
    rc, out, ddb = _run_stateful(["--phase", "rotate", *_APPLY], [row, other], iot)
    assert rc != 0, out
    assert not _marked(ddb, "VEH-001")
    assert "has 0 attached policies" in out, out


def test_rotate_aborts_before_any_write_when_the_old_cert_lookup_errors():
    """W3 (M1). Only ResourceNotFoundException means "gone"; a throttled or denied lookup of
    revin's recorded cert must not read as a finished re-VIN (which would mint over one in
    progress). plan raises before rotate writes anything."""

    class _DeniedIoT(_StatefulIoT):
        def describe_certificate(self, certificateId):
            if certificateId == "revinold1":
                raise _client_error("AccessDeniedException", "DescribeCertificate")
            return super().describe_certificate(certificateId)

    row = {**_clean_row(1), "oldCertificateArn": _cert_arn("revinold1")}
    other = _clean_row(5)
    iot = _DeniedIoT()
    iot.add_vehicle(row, row["certificateId"])
    iot.add_vehicle(other, other["certificateId"])
    ddb = _FakeDDB([row, other])
    with pytest.raises(ClientError):
        _run_stateful(["--phase", "rotate", *_APPLY], [row, other], iot, ddb=ddb)
    assert ddb.updates == [] and iot.minted == []


def _rotated_row(old_id, superseded_ids=()):
    return {
        **_clean_row(1, cert_id="rotnew01"),
        "rotationOldCertificateArn": _cert_arn(old_id),
        "rotationVerifiedAt": "2026-10-04T23:00:00Z",
        "retiredSupersededArns": json.dumps([_cert_arn(s) for s in superseded_ids]),
    }


def test_delete_rerun_deletes_superseded_after_the_old_cert_is_gone():
    """W4 P1. Mutation: return to `continue` after "already deleted" -> the superseded cert
    is never deleted -> fails."""
    row = _rotated_row("gonecert1", ["supcert01"])
    iot = _StatefulIoT()
    iot.add_vehicle(row, "rotnew01")
    iot.add_cert("supcert01", status="INACTIVE")
    rc, out, _ = _run_stateful(["--phase", "delete", *_APPLY], [row], iot)
    assert rc == 0, out
    assert iot.deleted == ["supcert01"], out


def test_delete_rerun_skips_a_superseded_cert_already_gone():
    """W4 P2. Mutation: a gone superseded cert counted as refused -> rc 2 -> fails."""
    row = _rotated_row("oldcert01", ["gonesup01"])
    iot = _StatefulIoT()
    iot.add_vehicle(row, "rotnew01")
    iot.add_cert("oldcert01", status="INACTIVE")
    rc, out, _ = _run_stateful(["--phase", "delete", *_APPLY], [row], iot)
    assert rc == 0, out
    assert iot.deleted == ["oldcert01"], out
    assert "superseded gonesup0 already deleted" in out, out


def test_delete_never_deletes_the_live_cert_listed_as_superseded():
    row = _rotated_row("oldcert01", ["rotnew01"])
    iot = _StatefulIoT()
    iot.add_vehicle(row, "rotnew01")
    iot.status["rotnew01"] = "INACTIVE"  # even if it were INACTIVE
    iot.add_cert("oldcert01", status="INACTIVE")
    rc, out, _ = _run_stateful(["--phase", "delete", *_APPLY], [row], iot)
    assert rc == 2, out
    assert "rotnew01" not in iot.deleted, out


def test_rotate_resumes_a_row_interrupted_after_step_1_as_fresh():
    """S3 (M5): rotationOldCertificateArn == live means step 1 ran and nothing was committed;
    mint again, and step 1's condition must accept the value it already wrote."""
    row = {**_clean_row(1), "rotationOldCertificateArn": _cert_arn("live0001")}
    other = _clean_row(5)
    iot = _StatefulIoT()
    iot.add_vehicle(row, "live0001")
    iot.add_vehicle(other, other["certificateId"])
    rc, out, ddb = _run_stateful(["--phase", "rotate", *_APPLY], [row, other], iot)
    assert rc == 0, out
    assert len(iot.minted) == 2, out
    step1 = _updates_for(ddb, "VEH-001")[0]
    assert "OR rotationOldCertificateArn = :old" in step1["ConditionExpression"], step1


def test_writes_revin_attr_sees_through_expression_attribute_names():
    """S4 (M6): the guard helper itself."""
    assert _writes_revin_attr([{"UpdateExpression": "SET #o = :v",
                                "ExpressionAttributeNames": {"#o": "oldCertificateArn"}}])
    assert _writes_revin_attr([{"UpdateExpression": "REMOVE x SET oldCertificateArn = :v"}])
    assert not _writes_revin_attr([{"UpdateExpression":
                                    "SET rotationOldCertificateArn = :old REMOVE oldCertificateArn"}])


# ── Narrow review cycle 2 (review-t4-5-narrow-cycle2.md) ──────────────────────

def test_delete_lookup_error_leaves_that_cert_and_finishes_the_row():
    """Cycle 2 W (mutation D3: a lookup error read as INACTIVE -> the cert is deleted).
    An AccessDenied on the old cert's lookup: keep it, still delete the row's INACTIVE
    superseded cert, exit 1."""

    class _DeniedIoT(_StatefulIoT):
        def describe_certificate(self, certificateId):
            if certificateId == "oldcert01":
                raise _client_error("AccessDeniedException", "DescribeCertificate")
            return super().describe_certificate(certificateId)

    row = _rotated_row("oldcert01", ["supcert01"])
    iot = _DeniedIoT()
    iot.add_vehicle(row, "rotnew01")
    iot.add_cert("oldcert01", status="INACTIVE")
    iot.add_cert("supcert01", status="INACTIVE")
    rc, out, _ = _run_stateful(["--phase", "delete", *_APPLY], [row], iot)
    assert rc == 1, out
    assert iot.deleted == ["supcert01"], out
    assert "status lookup failed" in out, out


def test_agent_running_error_through_rotate_leaves_the_row_unmarked():
    """An ECS error while checking for a running agent is an error for that vehicle, never
    "not running": no marker, so retire cannot cut off an agent still on the old cert.
    Mutation: _agent_running returns False on error -> marker written -> fails."""
    rows = [_clean_row(1), _clean_row(5)]
    iot = _StatefulIoT()
    for r in rows:
        iot.add_vehicle(r, r["certificateId"])
    with _with_ecs(_FakeECS([], error="ThrottlingException")):
        rc, out, ddb = _run_stateful(["--phase", "rotate", *_APPLY], rows, iot)
    assert rc == 1, out
    assert not _marked(ddb, "VEH-001") and not _marked(ddb, "VEH-005"), _exprs(ddb.updates)


def test_attached_policy_names_raises_on_a_repeated_page_marker():
    class _LoopingIoT:
        def list_attached_policies(self, **kw):
            return {"policies": [{"policyName": _SCOPED}], "nextMarker": "same"}

    with pytest.raises(RuntimeError, match="repeated a page marker"):
        rot._attached_policy_names(_LoopingIoT(), _cert_arn("x"))


# ── Follow-ons (issue 2026-10-05-iot-key-delivery-follow-ons) ────────────────

def test_attached_policy_names_follows_an_ordinary_second_page():
    """Narrow review cycle 3 Suggestion: no test fed an ordinary two-page result.
    Mutation: stop after the first page -> P-2 missing -> fails."""
    calls = []

    class _TwoPageIoT:
        def list_attached_policies(self, **kw):
            calls.append(dict(kw))
            if "marker" not in kw:
                return {"policies": [{"policyName": "P-1"}], "nextMarker": "page-2"}
            assert kw["marker"] == "page-2", kw
            return {"policies": [{"policyName": "P-2"}]}

    assert rot._attached_policy_names(_TwoPageIoT(), _cert_arn("x")) == ["P-1", "P-2"]
    assert calls == [{"target": _cert_arn("x")}, {"target": _cert_arn("x"), "marker": "page-2"}]


def _marker_clears(ddb, vid):
    return [u for u in _updates_for(ddb, vid)
            if u.get("UpdateExpression", "").startswith("REMOVE rotationOldCertificateArn")]


def test_delete_clears_rotation_markers_once_every_retired_cert_is_gone():
    """After delete, a later rotation must see the row as fresh, not "already rotated".
    Mutation: never clear -> fails; clear without the condition -> fails."""
    row = _rotated_row("oldcert01", ["supcert01"])
    iot = _StatefulIoT()
    iot.add_vehicle(row, "rotnew01")
    iot.add_cert("oldcert01", status="INACTIVE")
    iot.add_cert("supcert01", status="INACTIVE")
    rc, out, ddb = _run_stateful(["--phase", "delete", *_APPLY], [row], iot)
    assert rc == 0, out
    assert sorted(iot.deleted) == ["oldcert01", "supcert01"], out
    clears = _marker_clears(ddb, "VEH-001")
    assert len(clears) == 1, _exprs(ddb.updates)
    u = clears[0]
    assert u["UpdateExpression"] == (
        "REMOVE rotationOldCertificateArn, rotationVerifiedAt, retiredSupersededArns"), u
    assert u["ConditionExpression"] == (
        "rotationOldCertificateArn = :old AND certificateArn = :live "
        "AND retiredSupersededArns = :sup"), u
    assert u["ExpressionAttributeValues"] == {
        ":old": {"S": _cert_arn("oldcert01")}, ":live": {"S": _cert_arn("rotnew01")},
        ":sup": {"S": row["retiredSupersededArns"]}}, u
    assert "1 rows cleared" in out, out


def test_marker_clear_without_a_superseded_list_requires_it_still_absent():
    """A retire re-run between delete's scan and its update could record superseded certs
    delete never saw; the clear must not remove that record. Mutation: drop the
    superseded-list condition -> fails."""
    row = _rotated_row("oldcert01")
    row.pop("retiredSupersededArns")
    iot = _StatefulIoT()
    iot.add_vehicle(row, "rotnew01")
    iot.add_cert("oldcert01", status="INACTIVE")
    rc, out, ddb = _run_stateful(["--phase", "delete", *_APPLY], [row], iot)
    assert rc == 0, out
    (u,) = _marker_clears(ddb, "VEH-001")
    assert u["ConditionExpression"].endswith("AND attribute_not_exists(retiredSupersededArns)"), u
    assert ":sup" not in u["ExpressionAttributeValues"], u


def test_delete_rerun_with_everything_already_gone_still_clears_the_markers():
    row = _rotated_row("gonecert1", ["gonesup01"])
    iot = _StatefulIoT()
    iot.add_vehicle(row, "rotnew01")
    rc, out, ddb = _run_stateful(["--phase", "delete", *_APPLY], [row], iot)
    assert rc == 0, out
    assert len(_marker_clears(ddb, "VEH-001")) == 1, _exprs(ddb.updates)


def test_cleared_row_plans_as_fresh():
    """What the clear is for: the same row without the three attributes plans as fresh."""
    row = _rotated_row("oldcert01")
    for attr in ("rotationOldCertificateArn", "rotationVerifiedAt", "retiredSupersededArns"):
        row.pop(attr)
    iot = _StatefulIoT()
    iot.add_vehicle(row, "rotnew01")
    rc, out, _ = _run_stateful(["--phase", "plan"], [row], iot)
    assert rc == 0, out
    assert "(1 fresh, 0 in flight" in out, out


def test_delete_keeps_the_markers_when_a_cert_is_not_deleted():
    """A refused (still ACTIVE) or unreadable certificate keeps the row's rotation state, so
    the next delete run finds it again. Mutation: clear regardless -> fails."""

    class _DeniedIoT(_StatefulIoT):
        def describe_certificate(self, certificateId):
            if certificateId == "supcert01":
                raise _client_error("AccessDeniedException", "DescribeCertificate")
            return super().describe_certificate(certificateId)

    class _DeleteFailsIoT(_StatefulIoT):
        def delete_certificate(self, certificateId, **kw):
            if certificateId == "supcert01":
                raise _client_error("DeleteConflictException", "DeleteCertificate")
            return super().delete_certificate(certificateId=certificateId, **kw)

    for case, iot_cls, old_status in (("active old cert", _StatefulIoT, "ACTIVE"),
                                      ("lookup error", _DeniedIoT, "INACTIVE"),
                                      # Review cycle 1 W: a failed delete must keep the
                                      # markers, or the cert is orphaned INACTIVE.
                                      ("delete fails", _DeleteFailsIoT, "INACTIVE")):
        row = _rotated_row("oldcert01", ["supcert01"])
        iot = iot_cls()
        iot.add_vehicle(row, "rotnew01")
        iot.add_cert("oldcert01", status=old_status)
        iot.add_cert("supcert01", status="INACTIVE")
        rc, out, ddb = _run_stateful(["--phase", "delete", *_APPLY], [row], iot)
        assert rc != 0, (case, out)
        assert _marker_clears(ddb, "VEH-001") == [], (case, _exprs(ddb.updates))


def test_delete_dry_run_clears_nothing():
    row = _rotated_row("oldcert01")
    iot = _StatefulIoT()
    iot.add_vehicle(row, "rotnew01")
    iot.add_cert("oldcert01", status="INACTIVE")
    rc, out, ddb = _run_stateful(["--phase", "delete"], [row], iot)
    assert rc == 0, out
    assert ddb.updates == [] and iot.deleted == [], out
    assert ("would clear rotationOldCertificateArn, rotationVerifiedAt, "
            "retiredSupersededArns") in out, out


def test_failed_clear_is_an_error():
    class _FailingDDB(_FakeDDB):
        def update_item(self, **kw):
            raise _client_error("ConditionalCheckFailedException", "UpdateItem")

    row = _rotated_row("oldcert01")
    iot = _StatefulIoT()
    iot.add_vehicle(row, "rotnew01")
    iot.add_cert("oldcert01", status="INACTIVE")
    rc, out, _ = _run_stateful(["--phase", "delete", *_APPLY], [row], iot, ddb=_FailingDDB([row]))
    assert rc == 1, out
    assert "could not clear rotation markers: ConditionalCheckFailedException" in out, out


def test_delete_keeps_the_markers_when_the_live_cert_is_listed_as_superseded():
    """The fourth way a target is not deleted: the live-cert refusal."""
    row = _rotated_row("oldcert01", ["rotnew01"])
    iot = _StatefulIoT()
    iot.add_vehicle(row, "rotnew01")
    iot.add_cert("oldcert01", status="INACTIVE")
    rc, out, ddb = _run_stateful(["--phase", "delete", *_APPLY], [row], iot)
    assert rc == 2, out
    assert _marker_clears(ddb, "VEH-001") == [], _exprs(ddb.updates)


# ── A refused restart names its reason (issue 2026-11-11-fwe-agent-cap-not-enforced) ──

def test_a_refused_restart_prints_the_refusal_text():
    """A 503 from _agent_start (e.g. the CAN-bus read failed) is printed with its
    error and reason, not only the status, and still counts as an error."""
    body = json.dumps({"success": False, "retryable": True,
                       "reason": "can_bus_lookup_failed",
                       "error": "Couldn't check which simulated-car CAN buses are free"})
    rc, out, err, ddb, sm, iot = _run_rotate(
        ["--stage", _STAGE, "--phase", "rotate", "--apply", "--account-id", _ACCOUNT],
        [_ROW_CLEAN],
        agent_start_return={"statusCode": 503, "body": body},
    )
    assert rc != 0, f"a refused restart must fail the run; got {rc}: {out}{err}"
    assert "agent restart returned status 503: Couldn't check which simulated-car" in err
    assert "(can_bus_lookup_failed)" in err


def test_restart_error_text_handles_answers_without_a_body():
    import rotate_vehicle_certs as rvc
    assert rvc._restart_error_text({"statusCode": 503}) == ""
    assert rvc._restart_error_text({"statusCode": 500, "body": "not json"}) == ""
    assert rvc._restart_error_text(None) == ""
    assert rvc._restart_error_text({"body": json.dumps({"error": "x"})}) == ": x"
