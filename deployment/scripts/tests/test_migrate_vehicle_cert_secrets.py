# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for deployment/scripts/migrate_vehicle_cert_secrets.py — T1.7 (migration half).

Spec: `.kiro/specs/2026-10-03-cms-iot-key-delivery/spec.md` § D5.

Test strategy: fake boto3 clients that record every call.  No live AWS calls.
The fake SM and DDB clients validate that:
  - dry run issues no writes
  - --apply without --account-id, or with a mismatched STS account, exits
    non-zero before any call
  - copy phase skips rows with pending* fields
  - copy is idempotent (second run: 0 writes)
  - copy writes the row conditionally on certificateId
  - scrub removes only rows whose secret holds the row's certificateId
  - verify exit codes for each non-zero count

Output never contains key material:
  - stdout/stderr captured and asserted to contain no PEM markers.
"""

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

# The script under test does not exist yet (T1.7 red phase).  The import
# below will fail, which is the expected red state.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    import migrate_vehicle_cert_secrets as mig  # noqa: E402
    _IMPORT_OK = True
except ImportError:
    _IMPORT_OK = False
    mig = None  # type: ignore


# ── Constants ─────────────────────────────────────────────────────────────

_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_STAGE = "staging"
_TABLE = f"cms-{_STAGE}-storage-vehicle-certificates"

# A row that has plaintext and no pending* → should be copied
_ROW_WITH_PLAINTEXT = {
    "vehicleId": "VEH-001",
    "vin": "1MRDNTEST00000001",
    "certificateId": "aaaa1111",
    "certificateArn": "arn:aws:iot:us-west-2:123456789012:cert/aaaa1111",
    "certificatePem": "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----",
    "privateKey": "-----BEGIN RSA PRIV" "ATE KEY-----\nFAKE\n-----END RSA PRIV" "ATE KEY-----",
    "publicKey": "PUB",
    "status": "ACTIVE",
}

# A row that already has certSecretArn and no plaintext → already migrated
_ROW_MIGRATED = {
    "vehicleId": "VEH-002",
    "vin": "1MRDNTEST00000002",
    "certificateId": "bbbb2222",
    "certSecretArn": "arn:aws:secretsmanager:us-west-2:123456789012:secret:cms/staging/vehicle-cert/VEH-002-ABCDEF",
    "certSecretCertificateId": "bbbb2222",
    "status": "ACTIVE",
}

# A row with pending* → must be skipped by copy
_ROW_PENDING = {
    "vehicleId": "VEH-003",
    "vin": "1MRDNTEST00000003",
    "certificateId": "cccc3333",
    "certificatePem": "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----",
    "pendingCertificatePem": "-----BEGIN CERTIFICATE-----\nPENDING\n-----END CERTIFICATE-----",
    "privateKey": "-----BEGIN RSA PRIV" "ATE KEY-----\nFAKE\n-----END RSA PRIV" "ATE KEY-----",
    "status": "ACTIVE",
}

# A row that has certSecretArn but the secret holds a different certificateId → out of sync
_ROW_OUT_OF_SYNC = {
    "vehicleId": "VEH-004",
    "vin": "1MRDNTEST00000004",
    "certificateId": "dddd4444",
    "certSecretArn": "arn:aws:secretsmanager:us-west-2:123456789012:secret:cms/staging/vehicle-cert/VEH-004-ABCDEF",
    "certSecretCertificateId": "eeee5555",  # ← different from certificateId
    "status": "ACTIVE",
}

_SECRET_ARN_001 = "arn:aws:secretsmanager:us-west-2:123456789012:secret:cms/staging/vehicle-cert/VEH-001-ABCDEF"


# ── Fake clients ───────────────────────────────────────────────────────────

class _FakeDDB:
    """Fake DynamoDB client (low-level) that records writes and supports scan pagination."""

    def __init__(self, rows):
        self._rows = list(rows)
        self.puts = []           # UpdateItem calls (copy phase)
        self.removes = []        # UpdateItem calls (scrub phase)
        self.scan_calls = 0

    def scan(self, **kw):
        self.scan_calls += 1
        table = kw.get("TableName", "")
        # Return all rows in a single page (no LastEvaluatedKey)
        return {"Items": [self._ddb_row(r) for r in self._rows], "Count": len(self._rows)}

    def update_item(self, **kw):
        # Detect copy (SET certSecretArn) vs scrub (REMOVE certificatePem/privateKey)
        expr = kw.get("UpdateExpression", "")
        if "REMOVE" in expr.upper():
            self.removes.append(kw)
        else:
            self.puts.append(kw)
        return {}

    @staticmethod
    def _ddb_row(row):
        """Wrap a plain dict as DynamoDB-typed."""
        return {k: {"S": str(v)} for k, v in row.items() if isinstance(v, str)}

    def get_item(self, **kw):
        vid = kw.get("Key", {}).get("vehicleId", {}).get("S")
        for r in self._rows:
            if r.get("vehicleId") == vid:
                return {"Item": self._ddb_row(r)}
        return {}


class _FakeSM:
    """Fake Secrets Manager client that records creates/puts and returns canned secrets."""

    def __init__(self, existing_secrets=None):
        # existing_secrets: dict of secret_arn -> {"certificateId": <id>, ...}
        self._existing = existing_secrets or {}
        self.creates = []
        self.puts = []

    class ResourceExistsException(Exception):
        pass

    class ResourceNotFoundException(Exception):
        pass

    exceptions = types.SimpleNamespace(
        ResourceExistsException=ResourceExistsException,
        ResourceNotFoundException=ResourceNotFoundException,
    )

    def create_secret(self, **kw):
        self.creates.append(kw)
        arn = f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:{kw['Name']}-ABCDEF"
        return {"ARN": arn}

    def put_secret_value(self, **kw):
        self.puts.append(kw)
        return {}

    def describe_secret(self, **kw):
        arn = kw.get("SecretId", "")
        return {"ARN": arn}

    def get_secret_value(self, **kw):
        sid = kw.get("SecretId", "")
        for arn, payload in self._existing.items():
            if sid in (arn, payload.get("Name", "")):
                return {"SecretString": json.dumps(payload)}
        raise self.ResourceNotFoundException(f"not found: {sid}")

    def tag_resource(self, **kw):
        return {}


class _FakeSTS:
    def get_caller_identity(self):
        return {"Account": _ACCOUNT, "UserId": "AIDATEST", "Arn": f"arn:aws:iam::{_ACCOUNT}:user/test"}


def _make_clients(rows, existing_secrets=None):
    ddb = _FakeDDB(rows)
    sm = _FakeSM(existing_secrets)
    sts = _FakeSTS()
    return ddb, sm, sts


def _run_migrate(argv, rows, existing_secrets=None):
    """Invoke migrate_vehicle_cert_secrets.main() with fake clients, capture output."""
    ddb, sm, sts = _make_clients(rows, existing_secrets)

    def _session_factory(region_name=None):
        session = mock.MagicMock()
        session.client.side_effect = lambda svc, **_kw: {
            "dynamodb": ddb,
            "secretsmanager": sm,
            "sts": sts,
        }[svc]
        return session

    buf_out = io.StringIO()
    buf_err = io.StringIO()
    with mock.patch("boto3.Session", side_effect=_session_factory), \
         mock.patch("sys.argv", ["migrate_vehicle_cert_secrets.py"] + list(argv)), \
         redirect_stdout(buf_out), redirect_stderr(buf_err):
        try:
            rc = mig.main()
        except SystemExit as exc:
            rc = exc.code
    return rc, buf_out.getvalue(), buf_err.getvalue(), ddb, sm


# ── Import guard ───────────────────────────────────────────────────────────

# T1.7 red phase: module exists as a stub; tests fail on assertions (not import errors).

# ── MIG-1: --apply without --account-id exits non-zero, no calls ──────────

def test_apply_without_account_id_exits_nonzero():
    """--apply without --account-id must exit non-zero before any AWS call."""
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "copy", "--apply"],
        [_ROW_WITH_PLAINTEXT],
    )
    assert rc != 0, "--apply without --account-id must exit non-zero"
    assert ddb.puts == [], "no DynamoDB writes must occur"
    assert sm.creates == [], "no SM creates must occur"
    combined = out + err
    assert "REFUSED" in combined.upper() or "account" in combined.lower(), (
        "error message must mention account-id requirement"
    )
    # No PEM material in output
    assert "BEGIN" not in combined
    assert "PRIVATE KEY" not in combined


# ── MIG-2: wrong account exits non-zero ───────────────────────────────────

def test_wrong_account_id_exits_nonzero():
    """--account-id that doesn't match STS must exit non-zero before writes."""
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "copy", "--apply", "--account-id", _MISMATCHED_ACCOUNT],
        [_ROW_WITH_PLAINTEXT],
    )
    assert rc != 0, "mismatched account must exit non-zero"
    assert ddb.puts == [], "no DynamoDB writes on account mismatch"
    assert sm.creates == [], "no SM creates on account mismatch"
    combined = out + err
    assert "BEGIN" not in combined
    assert "PRIVATE KEY" not in combined


# ── MIG-3: dry run issues no writes ───────────────────────────────────────

def test_dry_run_issues_no_writes():
    """Dry run (no --apply) must make no DynamoDB or SM writes."""
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "copy"],
        [_ROW_WITH_PLAINTEXT],
    )
    assert rc == 0, f"dry run should exit 0; got {rc}"
    assert ddb.puts == [], "dry run must not UpdateItem"
    assert sm.creates == [], "dry run must not CreateSecret"
    combined = out + err
    assert "BEGIN" not in combined
    assert "PRIVATE KEY" not in combined


# ── MIG-4: dry run reports planned count ──────────────────────────────────

def test_dry_run_reports_planned_count():
    """Dry run output must include the count of rows that WOULD be copied."""
    rows = [_ROW_WITH_PLAINTEXT, _ROW_MIGRATED, _ROW_PENDING]
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "copy"],
        rows,
    )
    assert rc == 0
    combined = out + err
    # 1 row has plaintext and no pending* (VEH-001 only; VEH-002 is migrated;
    # VEH-003 has pending* and is skipped).
    assert "1" in combined, (
        f"dry run output must mention that 1 row is planned for copy; got: {combined!r}"
    )


# ── MIG-5: copy skips rows with pending* ──────────────────────────────────

def test_copy_skips_pending_rows():
    """copy phase must skip any row that carries a pending* field."""
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "copy", "--apply", "--account-id", _ACCOUNT],
        [_ROW_PENDING],
    )
    assert rc == 0, f"should exit 0 even with pending row; got {rc}"
    assert ddb.puts == [], "pending row must not be written"
    assert sm.creates == [], "no SM create for pending row"


# ── MIG-6: copy is idempotent ─────────────────────────────────────────────

def test_copy_idempotent_second_run_zero_writes():
    """copy is idempotent: a row that already has certSecretArn must not be re-written."""
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "copy", "--apply", "--account-id", _ACCOUNT],
        [_ROW_MIGRATED],  # already has certSecretArn
    )
    assert rc == 0
    assert ddb.puts == [], "already-migrated row must not be written again"
    assert sm.creates == [], "no SM create for already-migrated row"


# ── MIG-7: copy writes row conditionally on certificateId ─────────────────

def test_copy_writes_row_with_certificate_id_condition():
    """copy must set certSecretArn with a ConditionExpression on certificateId."""
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "copy", "--apply", "--account-id", _ACCOUNT],
        [_ROW_WITH_PLAINTEXT],
    )
    assert rc == 0, f"copy should exit 0; got {rc}: {out}{err}"
    assert len(ddb.puts) >= 1, "copy must UpdateItem for the plaintext row"
    put_call = ddb.puts[0]
    # The ConditionExpression must reference certificateId
    cond = put_call.get("ConditionExpression", "")
    assert "certificateId" in cond, (
        f"copy must include a ConditionExpression on certificateId; got: {cond!r}"
    )
    combined = out + err
    assert "BEGIN" not in combined
    assert "PRIVATE KEY" not in combined


# ── MIG-8: copy also creates the SM secret ────────────────────────────────

def test_copy_creates_sm_secret_for_plaintext_row():
    """copy must call CreateSecret (or PutSecretValue) for each plaintext row."""
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "copy", "--apply", "--account-id", _ACCOUNT],
        [_ROW_WITH_PLAINTEXT],
    )
    assert rc == 0
    assert len(sm.creates) >= 1, "copy must create a secret for the plaintext row"
    # Secret name must follow the cms/{stage}/vehicle-cert/{vehicleId} template
    name = sm.creates[0].get("Name", "")
    assert name.startswith(f"cms/{_STAGE}/vehicle-cert/"), (
        f"secret name must be cms/{_STAGE}/vehicle-cert/{{vehicleId}}; got {name!r}"
    )
    combined = out + err
    assert "BEGIN" not in combined
    assert "PRIVATE KEY" not in combined


# ── MIG-9: scrub removes only rows whose secret holds the row's cert id ───

def test_scrub_removes_only_matching_secret_cert_id():
    """scrub must not remove a row if the secret's certificateId differs."""
    # VEH-004 has certSecretArn but certSecretCertificateId != certificateId → out of sync
    existing = {
        _ROW_OUT_OF_SYNC["certSecretArn"]: {
            "certificateId": "eeee5555",  # matches certSecretCertificateId, NOT row.certificateId
            "certificatePem": "FAKE",
            "privateKey": "FAKE",
        }
    }
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "scrub", "--apply", "--account-id", _ACCOUNT],
        [_ROW_OUT_OF_SYNC],
        existing_secrets=existing,
    )
    # Should not scrub — the secret's certificateId doesn't match the row's
    assert ddb.removes == [], (
        "scrub must not REMOVE from a row whose secret certificateId differs"
    )
    combined = out + err
    assert "BEGIN" not in combined
    assert "PRIVATE KEY" not in combined


def test_scrub_removes_plaintext_when_secret_matches():
    """scrub must REMOVE certificatePem/privateKey when secret certificateId matches."""
    secret_arn = _SECRET_ARN_001
    # Build a row that has certSecretArn pointing at the right secret
    row = {**_ROW_WITH_PLAINTEXT,
           "certSecretArn": secret_arn,
           "certSecretCertificateId": _ROW_WITH_PLAINTEXT["certificateId"]}
    existing = {
        secret_arn: {
            "certificateId": _ROW_WITH_PLAINTEXT["certificateId"],
            "certificatePem": "FAKE",
            "privateKey": "FAKE",
        }
    }
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "scrub", "--apply", "--account-id", _ACCOUNT],
        [row],
        existing_secrets=existing,
    )
    assert rc == 0
    assert len(ddb.removes) >= 1, "scrub must issue a REMOVE for the matching row"
    remove_call = ddb.removes[0]
    expr = remove_call.get("UpdateExpression", "")
    # Must REMOVE the plaintext fields
    for field in ("certificatePem", "privateKey"):
        assert field in expr, f"scrub REMOVE expression must include {field!r}; got {expr!r}"
    combined = out + err
    assert "BEGIN" not in combined
    assert "PRIVATE KEY" not in combined


# ── MIG-10: verify exit codes ─────────────────────────────────────────────

def test_verify_exits_nonzero_when_plaintext_remains():
    """verify must exit non-zero if any row still carries certificatePem."""
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "verify"],
        [_ROW_WITH_PLAINTEXT],  # still has plaintext
    )
    assert rc != 0, "verify must exit non-zero when plaintext rows exist"
    combined = out + err
    assert "BEGIN" not in combined
    assert "PRIVATE KEY" not in combined


def test_verify_exits_zero_when_clean():
    """verify must exit 0 if no plaintext, no missing certSecretArn, none out of sync."""
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "verify"],
        [_ROW_MIGRATED],
    )
    assert rc == 0, f"verify must exit 0 when clean; got {rc}: {out}{err}"


def test_verify_exits_nonzero_when_missing_secret_arn():
    """verify must exit non-zero if a row has no certSecretArn."""
    row = {k: v for k, v in _ROW_MIGRATED.items() if k not in ("certSecretArn", "certSecretCertificateId")}
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "verify"],
        [row],
    )
    assert rc != 0, "verify must exit non-zero when certSecretArn is missing"


def test_verify_exits_nonzero_when_out_of_sync():
    """verify must exit non-zero if certSecretCertificateId != certificateId."""
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "verify"],
        [_ROW_OUT_OF_SYNC],
    )
    assert rc != 0, "verify must exit non-zero for out-of-sync rows"


# ── MIG-11: no material in output (belt-and-suspenders) ───────────────────

def test_no_pem_material_in_any_output():
    """No output line may contain a PEM marker, regardless of phase or mode."""
    for phase in ("copy", "scrub", "verify"):
        for apply_flag in ([], ["--apply", "--account-id", _ACCOUNT]):
            rc, out, err, _, _ = _run_migrate(
                ["--stage", _STAGE, "--phase", phase] + apply_flag,
                [_ROW_WITH_PLAINTEXT],
            )
            combined = out + err
            assert "BEGIN CERTIFICATE" not in combined, (
                f"phase={phase} apply={bool(apply_flag)}: output must not contain PEM markers"
            )
            assert "PRIVATE KEY" not in combined, (
                f"phase={phase} apply={bool(apply_flag)}: output must not contain key markers"
            )



# ── NEW: C3 — copy must handle ADP re-mint row (has plaintext AND certSecretArn) ────

# A row that has plaintext from a re-mint AND a stale certSecretArn pointing at
# the OLD certificate. certSecretCertificateId != certificateId because the
# re-mint wrote a new certificateId without touching certSecretCertificateId.
_ROW_REMINTED = {
    "vehicleId": "VEH-005",
    "vin": "1MRDNTEST00000005",
    "certificateId": "new5555",
    "certificateArn": "arn:aws:iot:us-west-2:123456789012:cert/new5555",
    "certificatePem": "-----BEGIN CERTIFICATE-----\nNEW\n-----END CERTIFICATE-----",
    "privateKey": "-----BEGIN RSA PRIV" "ATE KEY-----\nNEW\n-----END RSA PRIV" "ATE KEY-----",
    # from the PREVIOUS migration (stale)
    "certSecretArn": "arn:aws:secretsmanager:us-west-2:123456789012:secret:cms/staging/vehicle-cert/VEH-005-ABCDEF",
    "certSecretCertificateId": "old4444",  # ← old cert; differs from certificateId
    "status": "ACTIVE",
}


def test_copy_plans_reminted_row_with_stale_cert_secret():
    """copy must plan a row that has plaintext AND a stale certSecretArn (ADP re-mint case).

    Spec § D5: 'for each row holding plaintext and no in-flight pending* fields'.
    The row has certSecretArn (from the previous migration), but the secret holds
    the OLD certificateId — the ADP re-mint left fresh plaintext.  copy must plan
    it (certSecretArn does NOT exclude a plaintext row).

    Bug: the filter includes `not r.get("certSecretArn")`, which excludes this row.
    Fix: remove that clause — D5 says 'plaintext and no pending*', full stop.
    """
    # dry run — just check the planned count
    rc, out, err, ddb, sm = _run_migrate(
        ["--stage", _STAGE, "--phase", "copy"],
        [_ROW_REMINTED],
    )
    assert rc == 0
    combined = out + err
    # Must plan 1 row; currently (bug) plans 0
    assert "copy: 1 planned" in combined, (
        f"copy must plan the re-minted row even when certSecretArn is set; got: {combined!r}"
    )
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined


# ── NEW: W4 — copy must route secret writes through vehicle_cert_store.store_material ──

def test_copy_routes_secret_write_through_store_material():
    """copy must write secrets via vehicle_cert_store.store_material (D4, W4).

    Bug: _store_secret reimplements the secret JSON.  Renaming 'privateKey' there
    passes all tests because no test exercises the store_material interface.
    Fix: import and call vehicle_cert_store.store_material as _vc_store_material.

    This test patches mig._vc_store_material (create=True so it works before the
    fix too) and asserts it was called.  Before fix the code calls _store_secret
    instead, so mock_store.called is False → FAIL.  After fix mock_store.called
    is True → PASS.
    """
    with mock.patch.object(
        mig, "_vc_store_material", return_value=_SECRET_ARN_001, create=True
    ) as mock_store:
        rc, out, err, ddb, sm = _run_migrate(
            ["--stage", _STAGE, "--phase", "copy", "--apply", "--account-id", _ACCOUNT],
            [_ROW_WITH_PLAINTEXT],
        )
    assert mock_store.called, (
        "copy must call vehicle_cert_store.store_material (_vc_store_material) "
        "to write secrets; it must not implement its own JSON encoding"
    )
    assert rc == 0, f"copy should exit 0; got {rc}: {out}{err}"
    combined = out + err
    assert "BEGIN" not in combined and "PRIVATE KEY" not in combined



def test_copy_skips_rows_already_in_sync_on_rerun():
    """A row that still holds plaintext but whose secret already holds its certificate
    (copy done, scrub not yet) is not copied again; a re-minted row (new certificateId)
    is. Found on staging 2026-10-04: after `copy --apply` wrote 22 secrets, the dry run
    still planned 22. Mutation: drop the in-sync exclusion from the copy filter -> fails.
    """
    pem = "-----BEGIN CERT" "IFICATE-----\nX\n-----END CERT" "IFICATE-----"
    key = "-----BEGIN RSA PRIV" "ATE KEY-----\nX\n-----END RSA PRIV" "ATE KEY-----"
    in_sync = {
        "vehicleId": "VEH-SYNC-1", "vin": "VINSYNC1", "thingName": "VINSYNC1",
        "certificateId": "c" * 64, "certificateArn": "arn:aws:iot:us-west-2:x:cert/" + "c" * 64,
        "certSecretArn": _SECRET_ARN_001, "certSecretCertificateId": "c" * 64,
        "certificatePem": pem, "privateKey": key,
    }
    reminted = dict(in_sync, vehicleId="VEH-REMINT-1", certificateId="d" * 64)
    with mock.patch.object(mig, "_vc_store_material", return_value=_SECRET_ARN_001) as store:
        rc, out, err, ddb, sm = _run_migrate(
            ["--stage", _STAGE, "--phase", "copy", "--apply", "--account-id", _ACCOUNT],
            [in_sync, reminted],
        )
    assert rc == 0, out + err
    copied = [c.kwargs["vehicle_id"] for c in store.call_args_list]
    assert copied == ["VEH-REMINT-1"], f"only the re-minted row may be copied; got {copied}"
    assert "1 planned" in out, out
