# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""revin_iot.remint_vehicle: the IoT re-mint state machine.

DynamoDB is moto (real condition expressions); IoT is ``FakeIoT`` (stateful, parameters
validated against the botocore IoT model). Every test runs with dummy credentials and a
closed endpoint, so nothing can reach AWS.
"""
from __future__ import annotations

import os
import sys

import boto3
import pytest
from moto import mock_aws

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(_HERE, "..")))
sys.path.insert(0, _HERE)

import readonly_guard  # noqa: E402
import revin_iot  # noqa: E402
from _revin_fakes import ACCOUNT, LEGACY, REGION, SCOPED, SIM, FakeIoT, create_cms_tables  # noqa: E402

OLD = "DE" + "MO" + "0000000000011"
NEW = "MRDN0000002000011"
VID = "VEH-DEMO-PUB-011"
REF = ("MRDN0000002000012", "VEH-DEMO-PUB-012")
CTX = {"region": REGION, "account": ACCOUNT, "ref_vehicle": REF}
TABLE = "cms-staging-storage-vehicle-certificates"


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    """Dummy credentials and no config files: no real credential is reachable from a test.

    (Not a closed endpoint URL: moto intercepts by service hostname, so the endpoint stays
    the default and moto answers every DynamoDB call.)
    """
    for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "AWS_ENDPOINT_URL",
              "AWS_ENDPOINT_URL_DYNAMODB", "AWS_ENDPOINT_URL_IOT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    yield
    readonly_guard._uninstall_process_guard_for_tests()


@pytest.fixture
def env():
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=REGION)
        create_cms_tables(ddb)
        iot = FakeIoT()
        live = iot.add_thing(OLD, vehicle_id=VID)
        ddb.put_item(TableName=TABLE, Item={
            "vehicleId": {"S": VID}, "thingName": {"S": OLD}, "vin": {"S": OLD},
            "certificateArn": {"S": live}, "certificateId": {"S": iot.certs[live]["id"]},
            "certificatePem": {"S": "OLD-PEM"}, "privateKey": {"S": "OLD-KEY"},
            "publicKey": {"S": "OLD-PUB"}, "policyName": {"S": LEGACY}, "status": {"S": "ACTIVE"},
        })
        # SDV OTA D4: the registry row names the model thing type post_mint_provision assigns.
        ddb.put_item(TableName="cms-staging-storage-vehicles", Item={
            "vehicleId": {"S": VID}, "vin": {"S": OLD}, "modelManifestName": {"S": "MERIDIAN-AZIMUTH"},
        })
        yield iot, ddb, live


def _row(ddb) -> dict:
    return ddb.get_item(TableName=TABLE, Key={"vehicleId": {"S": VID}}, ConsistentRead=True)["Item"]


def _run(iot, ddb, apply=True, ctx=CTX):
    return revin_iot.remint_vehicle(iot, ddb, stage="staging", vehicle_id=VID, old_vin=OLD,
                                    new_vin=NEW, apply=apply, verify_ctx=ctx, sleep=lambda s: None)


def _assert_done(iot, ddb, old_cert):
    row = _row(ddb)
    assert row["thingName"]["S"] == NEW and row["vin"]["S"] == NEW
    assert row["policyName"]["S"] == SCOPED
    assert not any(a in row for a in revin_iot._PENDING_ATTRS)
    new_cert = row["certificateArn"]["S"]
    assert new_cert != old_cert
    assert row["oldCertificateArn"]["S"] == old_cert
    assert iot.attach[NEW] == [(new_cert, "EXCLUSIVE_THING")]
    assert iot.cert_policies[new_cert] == {SCOPED, SIM}
    assert iot.certs[new_cert]["status"] == "ACTIVE"
    assert iot.things[NEW]["attributes"] == {"vehicleId": VID}
    assert OLD not in iot.things
    assert old_cert not in iot.certs
    assert row["privateKey"]["S"].startswith("PRIV-") and row["certificatePem"]["S"].startswith("PEM-")
    return new_cert


# ── happy path and idempotency ────────────────────────────────────────────

def test_full_apply_moves_vehicle_to_new_thing_and_retires_old(env):
    iot, ddb, live = env
    res = _run(iot, ddb)
    assert res["status"] == revin_iot.RESULT_STATUS_OK, res
    assert res["state"] == revin_iot.STATE_FRESH
    _assert_done(iot, ddb, live)
    assert res["steps"]["verify_authorization"]["passed"] is True


def test_rerun_on_completed_vehicle_leaves_live_cert_untouched(env):
    """Cycle-3 C-1: a re-run must not detach, deactivate or delete the working certificate."""
    iot, ddb, live = env
    assert _run(iot, ddb)["status"] == "ok"
    new_cert = _row(ddb)["certificateArn"]["S"]
    iot.calls.clear()
    res = _run(iot, ddb)
    assert res["status"] == "ok" and res["state"] == revin_iot.STATE_COMMITTED, res
    assert iot.writes() == []
    assert iot.certs[new_cert]["status"] == "ACTIVE"
    assert iot.cert_policies[new_cert] == {SCOPED, SIM}
    assert iot.attach[NEW] == [(new_cert, "EXCLUSIVE_THING")]


def test_dry_run_issues_only_reads_and_plans(env):
    iot, ddb, live = env
    before = _row(ddb)
    res = _run(iot, ddb, apply=False)
    assert res["status"] == revin_iot.RESULT_STATUS_PLANNED, res
    assert iot.writes() == []
    assert _row(ddb) == before
    assert res["steps"]["old_binding"] == "ok"
    assert res["steps"]["old_binding_authorization"]["passed"] is True


@pytest.mark.parametrize("legacy_attached", [True, False])
def test_authorization_skips_the_legacy_policy_only_when_attached(env, legacy_attached):
    """Staging dry run 2026-10-02: TestAuthorization rejects skipping an unattached policy."""
    iot, ddb, live = env
    if legacy_attached:
        iot.cert_policies[live].add(LEGACY)
    out = revin_iot.authorization_verify(iot, stage="staging", verify_ctx=CTX, thing_name=OLD,
                                         vehicle_id=VID, cert_arn=live)
    assert out["passed"] is True
    sent = [kw for m, kw in iot.calls if m == "test_authorization"]
    assert sent and all(kw.get("policyNamesToSkip", []) == ([LEGACY] if legacy_attached else [])
                        for kw in sent)


def test_dry_run_reads_the_cert_row_and_refuses_a_row_that_is_not_the_old_principal(env):
    """Cycle-3 W-3: the cert-row check runs in the dry run too."""
    iot, ddb, live = env
    other = iot.mint()
    ddb.update_item(TableName=TABLE, Key={"vehicleId": {"S": VID}},
                    UpdateExpression="SET certificateArn = :a", ExpressionAttributeValues={":a": {"S": other}})
    res = _run(iot, ddb, apply=False)
    assert res["status"] == "failed" and "not exactly the cert row" in res["error"]


def test_apply_refuses_when_row_cert_is_not_old_things_principal(env):
    iot, ddb, live = env
    other = iot.mint()
    ddb.update_item(TableName=TABLE, Key={"vehicleId": {"S": VID}},
                    UpdateExpression="SET certificateArn = :a", ExpressionAttributeValues={":a": {"S": other}})
    res = _run(iot, ddb)
    assert res["status"] == "failed"
    assert iot.writes() == []
    assert "oldCertificateArn" not in _row(ddb)


def test_shared_old_cert_refuses_before_any_write(env):
    """Cycle-3 W-2 / W5d: the share check comes first; nothing is detached or deleted."""
    iot, ddb, live = env
    iot.things["OTHER"] = {"attributes": {}}
    iot.attach["OTHER"] = [(live, "NON_EXCLUSIVE_THING")]
    res = _run(iot, ddb)
    assert res["status"] == "failed" and "another thing" in res["error"]
    assert iot.writes() == []
    assert iot.certs[live]["status"] == "ACTIVE" and iot.cert_policies[live] == {SCOPED}


def test_retire_refuses_shared_old_cert_after_commit(env):
    """A cert that became shared after the commit is not touched (W5d)."""
    iot, ddb, live = env
    iot.fail["detach_thing_principal"] = (1, "ThrottlingException")
    assert _run(iot, ddb)["status"] == "failed"
    assert _row(ddb)["thingName"]["S"] == NEW  # committed
    iot.things["OTHER"] = {"attributes": {}}
    iot.attach["OTHER"] = [(live, "NON_EXCLUSIVE_THING")]
    del iot.fail["detach_thing_principal"]
    iot.calls.clear()
    res = _run(iot, ddb)
    assert res["status"] == "failed" and "another thing" in res["error"]
    assert not [w for w in iot.writes() if w != "update_thing"]
    assert iot.cert_policies[live] == {SCOPED} and iot.certs[live]["status"] == "ACTIVE"


# ── fail-closed reads (W-2) ───────────────────────────────────────────────

@pytest.mark.parametrize("op,offset", [
    ("describe_certificate", 2),   # 1st call checks the new cert; 2nd is the retire's status read
    ("list_attached_policies", 2),  # 1st is the new-binding check; 2nd is the retire's
    ("list_principal_things", 1),   # first call is the retire's share check
])
def test_throttled_read_in_retire_keeps_old_cert_and_old_thing(env, op, offset):
    """Cycle-3 W-2: a throttled describe/list in the retire step must not read as 'absent'."""
    iot, ddb, live = env
    iot.fail["detach_thing_principal"] = (1, "ThrottlingException")
    assert _run(iot, ddb)["status"] == "failed"
    assert _row(ddb)["thingName"]["S"] == NEW  # committed; the old cert is still attached
    iot.fail = {op: (iot._n.get(op, 0) + offset, "ThrottlingException")}
    res = _run(iot, ddb)
    assert res["status"] == "failed" and "ThrottlingException" in res["error"], res
    assert live in iot.certs and iot.certs[live]["status"] == "ACTIVE"
    assert OLD in iot.things, "the old thing must not be deleted while its cert is unaccounted for"
    assert "delete_thing" not in iot.writes() and "delete_certificate" not in iot.writes()


def test_describe_thing_error_other_than_not_found_raises(env):
    iot, ddb, live = env
    iot.fail["describe_thing"] = (1, "ThrottlingException")
    res = _run(iot, ddb)
    assert res["status"] == "failed"
    assert iot.writes() == []


def test_describe_thing_throttle_is_not_read_as_absent():
    iot = FakeIoT()
    iot.add_thing(OLD, vehicle_id=VID)
    iot.fail["describe_thing"] = (1, "ThrottlingException")
    with pytest.raises(Exception, match="Throttling"):
        revin_iot._describe_thing(iot, OLD)
    assert revin_iot._describe_thing(iot, "absent-thing") is None


def test_throttled_lookup_of_the_new_thing_does_not_mint(env):
    """A throttled describe of the new thing must not read as 'no thing, no certificate'."""
    iot, ddb, live = env
    stray = iot.mint()
    iot.things[NEW] = {"attributes": {}}
    iot.attach[NEW] = [(stray, "EXCLUSIVE_THING")]
    # describe_thing calls in a fresh apply: old (binding), old (clear attr), new (in _mint)
    iot.fail["describe_thing"] = (3, "ThrottlingException")
    res = _run(iot, ddb)
    assert res["status"] == "failed" and "Throttling" in res["error"]
    assert iot.minted == 0


@pytest.mark.parametrize("defect,key", [
    ("attr", "vehicleid_attr"), ("nonexclusive", "single_exclusive_principal"),
    ("second_principal", "single_exclusive_principal"), ("policy", "only_scoped_policy"),
    ("extra_policy", "only_scoped_policy"), ("no_sim_policy", "only_scoped_policy"),
    ("inactive", "cert_active"),
    ("duplicate_vid", "vehicleid_unique"),
])
def test_check_new_binding_checks_each_property(defect, key):
    iot = FakeIoT()
    cert = iot.add_thing(NEW, vehicle_id=VID)
    iot.cert_policies[cert].add(SIM)  # a re-VINned cert holds both CMS device policies
    assert revin_iot.check_new_binding(iot, new_vin=NEW, vehicle_id=VID, cert_arn=cert)["ok"] is True
    if defect == "attr":
        iot.things[NEW]["attributes"] = {}
    elif defect == "nonexclusive":
        iot.attach[NEW] = [(cert, "NON_EXCLUSIVE_THING")]
    elif defect == "second_principal":
        iot.attach[NEW].append((iot.mint(), "NON_EXCLUSIVE_THING"))
    elif defect == "policy":
        iot.cert_policies[cert] = {LEGACY}
    elif defect == "extra_policy":
        iot.cert_policies[cert] = {SCOPED, SIM, LEGACY}
    elif defect == "no_sim_policy":
        iot.cert_policies[cert] = {SCOPED}
    elif defect == "inactive":
        iot.certs[cert]["status"] = "INACTIVE"
    else:
        iot.add_thing("OTHER", vehicle_id=VID)
    out = revin_iot.check_new_binding(iot, new_vin=NEW, vehicle_id=VID, cert_arn=cert)
    assert out[key] is False and out["ok"] is False


# ── resume from every interruption point ──────────────────────────────────

@pytest.mark.parametrize("op,nth", [
    ("update_thing", 1),                  # clearing the old attribute
    ("create_keys_and_certificate", 1),
    ("create_thing", 1),                  # inside post_mint_provision
    ("attach_thing_principal", 1),
    ("attach_principal_policy", 1),
    ("test_authorization", 1),
    ("detach_thing_principal", 1),
    ("detach_policy", 1),
    ("update_certificate", 1),
    ("delete_certificate", 1),
    ("delete_thing", 1),
])
def test_failure_then_rerun_completes_with_one_new_cert(env, op, nth):
    iot, ddb, live = env
    iot.fail[op] = (nth, "ThrottlingException")
    first = _run(iot, ddb)
    assert first["status"] == "failed"
    assert live in iot.certs or _row(ddb)["thingName"]["S"] == NEW
    del iot.fail[op]
    second = _run(iot, ddb)
    assert second["status"] == "ok", second
    _assert_done(iot, ddb, live)
    assert len(iot.certs) == 1, "exactly one certificate (the new one) remains"
    assert iot.minted == 1, "a re-run reuses the pending certificate instead of minting again"


def test_persist_failure_retires_the_unrecorded_cert(env, monkeypatch):
    iot, ddb, live = env
    real = revin_iot._persist_pending

    def boom(*a, **k):
        raise RuntimeError("persist failed")

    monkeypatch.setattr(revin_iot, "_persist_pending", boom)
    res = _run(iot, ddb)
    assert res["status"] == "failed"
    assert set(iot.certs) == {live}, "the minted cert was retired"
    monkeypatch.setattr(revin_iot, "_persist_pending", real)
    assert _run(iot, ddb)["status"] == "ok"
    _assert_done(iot, ddb, live)


def test_persist_and_retire_both_failing_names_the_orphan_cert(env, monkeypatch):
    """Security S1: the minted cert cannot be found by a re-run, so the record must name it."""
    iot, ddb, live = env

    def boom(*a, **k):
        raise RuntimeError("persist failed")

    monkeypatch.setattr(revin_iot, "_persist_pending", boom)
    iot.fail["update_certificate"] = (1, "ThrottlingException")  # the retire's deactivate
    res = _run(iot, ddb)
    assert res["status"] == "failed"
    orphans = set(iot.certs) - {live}
    assert len(orphans) == 1, "the double failure leaves exactly the minted cert behind"
    orphan_id = iot.certs[orphans.pop()]["id"]
    text = repr(res)
    assert res["steps"]["orphan_certificate"] == revin_iot.digest(orphan_id), text
    assert "by hand" in text and orphan_id not in text, text


def test_pending_cert_is_reused_not_reminted(env):
    iot, ddb, live = env
    iot.fail["attach_thing_principal"] = (1, "ThrottlingException")
    assert _run(iot, ddb)["status"] == "failed"
    pending = _row(ddb)["pendingCertificateArn"]["S"]
    del iot.fail["attach_thing_principal"]
    assert _run(iot, ddb)["status"] == "ok"
    assert _row(ddb)["certificateArn"]["S"] == pending


def test_unknown_cert_on_new_thing_fails_without_deleting_it(env):
    iot, ddb, live = env
    stray = iot.mint()
    iot.things[NEW] = {"attributes": {}}
    iot.attach[NEW] = [(stray, "EXCLUSIVE_THING")]
    res = _run(iot, ddb)
    assert res["status"] == "failed"
    assert iot.minted == 0, "no certificate is minted for a thing that already holds one"
    assert stray in iot.certs and iot.certs[stray]["status"] == "ACTIVE"
    assert not any(m in ("update_certificate", "delete_certificate", "detach_thing_principal")
                   for m in iot.writes())


def test_dry_run_refuses_when_another_thing_carries_the_vehicle_id(env):
    iot, ddb, live = env
    iot.add_thing("SOME-OTHER-THING", vehicle_id=VID)
    res = _run(iot, ddb, apply=False)
    assert res["status"] == "failed" and "another thing" in res["error"]


def test_persist_pending_never_overwrites_a_pending_cert(env):
    iot, ddb, live = env
    revin_iot._record_old(ddb, "staging", VID, old_vin=OLD, live_arn=live)
    mat = {"certificateArn": "a", "certificateId": "i", "certificatePem": "p", "privateKey": "k",
           "publicKey": "u"}
    revin_iot._persist_pending(ddb, "staging", VID, live_arn=live, mat=mat)
    with pytest.raises(Exception, match="ConditionalCheckFailed"):
        revin_iot._persist_pending(ddb, "staging", VID, live_arn=live, mat={**mat, "certificateId": "j"})
    assert _row(ddb)["pendingCertificateId"]["S"] == "i"


def test_commit_only_moves_the_expected_pending_cert(env):
    iot, ddb, live = env
    revin_iot._record_old(ddb, "staging", VID, old_vin=OLD, live_arn=live)
    mat = {"certificateArn": "a", "certificateId": "i", "certificatePem": "p", "privateKey": "k",
           "publicKey": "u"}
    revin_iot._persist_pending(ddb, "staging", VID, live_arn=live, mat=mat)
    row = _row(ddb)
    row["pendingCertificateId"] = {"S": "someone-else"}
    with pytest.raises(Exception, match="ConditionalCheckFailed"):
        revin_iot._commit(ddb, "staging", VID, row=row, new_vin=NEW, old_vin=OLD)
    assert _row(ddb)["thingName"]["S"] == OLD


def test_dry_run_installs_the_guard_on_real_clients(monkeypatch, tmp_path):
    """Defence in depth: a caller without the process guard still cannot write through them."""
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    s = boto3.Session(region_name=REGION)
    iot, ddb = s.client("iot"), s.client("dynamodb")
    revin_iot.remint_vehicle(iot, ddb, stage="staging", vehicle_id=VID, old_vin=OLD, new_vin=NEW,
                             apply=False)
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        iot.delete_thing(thingName="x")
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        ddb.delete_item(TableName=TABLE, Key={"vehicleId": {"S": VID}})


# ── verification gates the commit and the retire ──────────────────────────

def test_structural_failure_blocks_commit(env, monkeypatch):
    iot, ddb, live = env
    monkeypatch.setattr(revin_iot, "post_mint_provision",
                        lambda c, s, t, v, a: c.create_thing(thingName=t, attributePayload={"attributes": {"vehicleId": v}}))
    res = _run(iot, ddb)
    assert res["status"] == "failed" and "structural" in res["error"]
    assert _row(ddb)["thingName"]["S"] == OLD
    assert live in iot.certs and iot.certs[live]["status"] == "ACTIVE"


@pytest.mark.parametrize("defect", ["policy", "attr", "nonexclusive"])
def test_each_structural_property_is_checked(env, monkeypatch, defect):
    iot, ddb, live = env
    real = revin_iot.post_mint_provision

    def provision(c, stage, thing, vid, arn):
        real(c, stage, thing, vid, arn)
        if defect == "policy":
            c.cert_policies[arn] = {LEGACY}
        elif defect == "attr":
            c.things[thing]["attributes"] = {"vehicleId": "SOMEONE-ELSE"}
        else:
            c.attach[thing] = [(arn, "NON_EXCLUSIVE_THING")]

    monkeypatch.setattr(revin_iot, "post_mint_provision", provision)
    res = _run(iot, ddb)
    assert res["status"] == "failed"
    assert _row(ddb)["thingName"]["S"] == OLD
    assert live in iot.certs


def test_authorization_matrix_failure_blocks_commit(env, monkeypatch):
    iot, ddb, live = env
    monkeypatch.setattr(iot, "test_authorization",
                        lambda **kw: {"authResults": [{"authInfo": a, "authDecision": "IMPLICIT_DENY"}
                                                      for a in kw["authInfos"]]})
    res = _run(iot, ddb)
    assert res["status"] == "failed" and "TestAuthorization" in res["error"]
    assert _row(ddb)["thingName"]["S"] == OLD
    assert live in iot.certs


def _commit_then_stop(iot, ddb):
    iot.fail["detach_thing_principal"] = (1, "ThrottlingException")
    assert _run(iot, ddb)["status"] == "failed"
    assert _row(ddb)["thingName"]["S"] == NEW
    del iot.fail["detach_thing_principal"]


def test_authorization_failure_after_commit_keeps_the_old_cert(env, monkeypatch):
    iot, ddb, live = env
    _commit_then_stop(iot, ddb)
    monkeypatch.setattr(iot, "test_authorization",
                        lambda **kw: {"authResults": [{"authInfo": a, "authDecision": "IMPLICIT_DENY"}
                                                      for a in kw["authInfos"]]})
    res = _run(iot, ddb)
    assert res["status"] == "failed" and "TestAuthorization" in res["error"]
    assert live in iot.certs and iot.cert_policies[live] == {SCOPED} and OLD in iot.things


def test_broken_new_binding_after_commit_keeps_the_old_cert(env):
    iot, ddb, live = env
    _commit_then_stop(iot, ddb)
    new_cert = _row(ddb)["certificateArn"]["S"]
    iot.cert_policies[new_cert] = set()
    res = _run(iot, ddb)
    assert res["status"] == "failed" and "no longer verifies" in res["error"]
    assert live in iot.certs and OLD in iot.things


def test_redact_removes_vins_ids_arns_and_cert_ids():
    arn = f"arn:aws:iot:{REGION}:{ACCOUNT}:cert/" + "ab" * 32
    msg = revin_iot._redact(f"thing {OLD} for {VID} with {arn} and id {'cd' * 32}", [OLD, VID])
    for s in (OLD, VID, arn, "cd" * 32, ACCOUNT):
        assert s not in msg


def test_redact_removes_arns_of_any_service():
    """Security S5: a DynamoDB or IAM ARN in an error message is dropped too."""
    for arn in (f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/cms-staging-storage-vehicle-certificates",
                f"arn:aws:iam::{ACCOUNT}:role/some-role", f"arn:aws:sts::{ACCOUNT}:assumed-role/r/s"):
        msg = revin_iot._redact(f"denied on {arn}, retry", [])
        assert arn not in msg and ACCOUNT not in msg and "<arn>" in msg, msg


def test_apply_without_verify_ctx_is_refused(env):
    iot, ddb, live = env
    with pytest.raises(ValueError):
        _run(iot, ddb, ctx=None)


@pytest.mark.parametrize("apply", [True, False])
def test_policy_drift_refuses_before_any_write(env, apply):
    """post_mint_provision would republish the shared scoped policy for every vehicle."""
    iot, ddb, live = env
    iot.policies[SCOPED] = '{"Version": "2012-10-17", "Statement": []}'
    res = _run(iot, ddb, apply=apply)
    assert res["status"] == "failed" and "differs" in res["error"]
    assert iot.writes() == []
    assert "oldCertificateArn" not in _row(ddb)


@pytest.mark.parametrize("missing", [True, False])
def test_sim_policy_drift_or_absence_refuses_before_any_write(env, missing):
    """The sim policy is shared too (issue 2026-12-17-device-policy-sim-client-ids-any-cert):
    a drifted one would be republished for every vehicle, and a missing one created here."""
    iot, ddb, live = env
    if missing:
        del iot.policies[SIM]
    else:
        iot.policies[SIM] = '{"Version": "2012-10-17", "Statement": []}'
    res = _run(iot, ddb, apply=True)
    assert res["status"] == "failed"
    assert ("sim policy does not exist" if missing else "live sim policy differs") in res["error"]
    assert iot.writes() == []
    assert "oldCertificateArn" not in _row(ddb)


@pytest.mark.parametrize("model", [None, "", "MERIDIAN.AZIMUTH"])
def test_vehicle_without_a_usable_model_is_refused_before_any_write(env, model):
    """SDV OTA D4 (T5.1): the thing type is the registry row's modelManifestName; without a valid one the
    re-VIN fails this vehicle before the first IoT or DynamoDB write (errors are reported per vehicle)."""
    iot, ddb, live = env
    item = {"vehicleId": {"S": VID}, "vin": {"S": OLD}}
    if model is not None:
        item["modelManifestName"] = {"S": model}
    ddb.put_item(TableName="cms-staging-storage-vehicles", Item=item)
    before = _row(ddb)
    with pytest.raises(revin_iot.RemintRefused, match="model thing type"):
        revin_iot._model_thing_type(ddb, "staging", VID)
    iot.calls.clear()
    res = _run(iot, ddb)
    assert res["status"] == revin_iot.RESULT_STATUS_FAILED, res
    assert "RemintRefused" in res["error"] and "model thing type" in res["error"]
    assert res["steps"] == {}
    assert iot.writes() == []
    assert _row(ddb) == before
    assert iot.certs[live]["status"] == "ACTIVE" and OLD in iot.things and NEW not in iot.things


def test_registry_lag_is_waited_out(env):
    iot, ddb, live = env
    iot.registry_lag = 3
    assert _run(iot, ddb)["status"] == "ok"


# ── row-state guards ──────────────────────────────────────────────────────

def test_retire_refuses_the_live_certificate():
    with pytest.raises(revin_iot.RemintRefused):
        revin_iot._retire_cert(FakeIoT(), "arn:aws:iot:r:a:cert/" + "0" * 64, own_thing="x",
                               live_arn="arn:aws:iot:r:a:cert/" + "0" * 64, sleep=lambda s: None,
                               steps={}, label="x")


@pytest.mark.parametrize("row,msg", [
    ({}, "no vehicle-certificates row"),
    ({"thingName": {"S": "X"}, "certificateArn": {"S": "a"}}, "neither"),
    ({"thingName": {"S": NEW}, "vin": {"S": NEW}, "certificateArn": {"S": "a"}}, "no distinct recorded"),
    ({"thingName": {"S": NEW}, "vin": {"S": NEW}, "certificateArn": {"S": "a"},
      "oldCertificateArn": {"S": "a"}}, "no distinct recorded"),
    ({"thingName": {"S": OLD}, "certificateArn": {"S": "a"}, "oldCertificateArn": {"S": "b"}}, "differs"),
    ({"thingName": {"S": OLD}, "certificateArn": {"S": "a"}, "pendingCertificateArn": {"S": "p"},
      "pendingCertificateId": {"S": "i"}}, "pending cert without"),
])
def test_classify_refuses_unknown_shapes(row, msg):
    with pytest.raises(revin_iot.RemintRefused, match=msg):
        revin_iot.classify(row, old_vin=OLD, new_vin=NEW)


def test_empty_recorded_old_arn_is_refused():
    """An empty oldCertificateArn could never advance (_record_old needs it absent)."""
    row = {"thingName": {"S": OLD}, "certificateArn": {"S": "a"}, "oldCertificateArn": {"S": ""}}
    with pytest.raises(revin_iot.RemintRefused, match="empty"):
        revin_iot.classify(row, old_vin=OLD, new_vin=NEW)


def test_pending_cert_is_not_provisioned_onto_a_thing_holding_another_cert(env):
    iot, ddb, live = env
    iot.fail["attach_thing_principal"] = (1, "ThrottlingException")
    assert _run(iot, ddb)["status"] == "failed"
    pending = _row(ddb)["pendingCertificateArn"]["S"]
    stray = iot.mint()
    iot.attach[NEW] = [(stray, "EXCLUSIVE_THING")]
    del iot.fail["attach_thing_principal"]
    iot.calls.clear()
    res = _run(iot, ddb)
    assert res["status"] == "failed" and "other than the pending" in res["error"]
    assert iot.attach[NEW] == [(stray, "EXCLUSIVE_THING")]
    assert "attach_thing_principal" not in iot.writes() and pending in iot.certs


def test_record_old_is_conditional(env):
    iot, ddb, live = env
    revin_iot._record_old(ddb, "staging", VID, old_vin=OLD, live_arn=live)
    with pytest.raises(Exception) as ei:
        revin_iot._record_old(ddb, "staging", VID, old_vin=OLD, live_arn=live)
    assert "ConditionalCheckFailed" in str(ei.value)


def test_results_never_contain_vins_arns_or_key_material(env):
    iot, ddb, live = env
    iot.fail["delete_thing"] = (1, "ThrottlingException")
    res = _run(iot, ddb)
    text = repr(res)
    for s in (OLD, NEW, live, "PRIV-", "PEM-", "OLD-KEY"):
        assert s not in text


def test_stage_guard():
    with pytest.raises(ValueError):
        revin_iot.remint_vehicle(None, None, stage="prod", vehicle_id=VID, old_vin=OLD,
                                 new_vin=NEW, apply=False)
