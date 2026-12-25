# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for deployment/scripts/sim_device_policy.py.

Issue: issues/2026-12-17-device-policy-sim-client-ids-any-cert (review cycle 1, Warnings 1-2).
Fakes record every IoT call; one test drives main() with botocore Stubbers under the real
process guard. No live AWS: every client here is stubbed, so the rollout's live check
(report.md § Fix design, "Rollout order") is still the live gate.

Mutants run at write time (each made a named test fail, then reverted):
  M1 sweep skips a certificate (iterate ``certs[1:]``)      -> test_sweep_apply_attaches_every_lacking_cert
  M2 check passes a wide scoped document (findings = [])    -> test_check_a_fails_wide_scoped_doc_when_expect_narrow
  M3 check ignores a cert lacking the sim policy (no fail)  -> test_check_b_fails_when_a_cert_lacks_sim
  M4 stored-key rule accepts certificateId absent (None==None) -> test_stored_key_rule
  M5 sweep drops the recorded old certificates              -> test_stored_key_rule
  M6 (c) ignores things missing from the table              -> test_check_c_fails_for_uncovered_sim_thing
Security review cycle 1 Suggestions 1-3 (v0.6.1 S5, spec 2026-12-21-v061-s5-s7 T2):
  M16 DescribeSecret: every error treated as "secret gone"   -> test_main_describe_secret_access_denied_exits_1
  M30 action match exact again (no wildcard)                 -> test_check_a_fails_wide_scoped_doc_when_expect_narrow[conn_star]
  M31 NotAction ignored                                       -> ...[not_action]
  M32 NotAction counted as Connect even when it lists iot:Connect
                                                              -> test_wide_connect_findings_does_not_flag_..[notaction_connect]
  M33 Condition not compared                                  -> ...[no_condition], ...[other_condition]
  M34 (a) drift from render info only under --expect-narrow   -> ...[drift_only]
  M35 publish-scoped accepts an empty set                     -> test_publish_scoped_refuses_on_empty_stored_key_set
  M36 (b) passes on 0 certs                                   -> test_check_b_fails_on_zero_stored_key_certs_unless_allow_empty
  M37 (c) passes on 0 things                                  -> test_check_c_fails_on_zero_things_seen_unless_allow_empty
  M38 --allow-empty not passed through main()                 -> test_main_allow_empty_reaches_check_and_publish_scoped
"""
from __future__ import annotations

import io
import json
import os
import sys
from contextlib import redirect_stderr, redirect_stdout

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import readonly_guard  # noqa: E402
import sim_device_policy as sdp  # noqa: E402
from iot_device_policy import (  # noqa: E402
    SCOPED_POLICY_NAME, SIM_POLICY_NAME, render_device_policy, render_sim_policy,
)

_STAGE = "staging"
_TABLE = f"cms-{_STAGE}-storage-vehicle-certificates"
_ACCOUNT = "123456789012"
_P = "arn:aws:iot:*:*:"
_T = "${iot:Connection.Thing.ThingName}"


def _arn(cid: str) -> str:
    return f"arn:aws:iot:us-west-2:{_ACCOUNT}:cert/{cid}"


def _err(code: str, op: str = "Op") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


def _wide_scoped(stage: str = _STAGE) -> dict:
    """The pre-narrowing scoped document: statement 1 also grants -sim and -sim-*."""
    doc = render_device_policy(stage)
    doc["Statement"][0]["Resource"] = [_P + "client/" + _T, _P + "client/" + _T + "-sim",
                                       _P + "client/" + _T + "-sim-*"]
    return doc


def _row(vid, thing, cid, *, secret=True, sync=True, **extra):
    item = {"vehicleId": {"S": vid}, "thingName": {"S": thing},
            "certificateId": {"S": cid}, "certificateArn": {"S": _arn(cid)}}
    if secret:
        item["certSecretArn"] = {"S": f"arn:aws:secretsmanager:us-west-2:{_ACCOUNT}:secret:cms/{_STAGE}/vehicle-cert/{vid}-AbCdEf"}
        item["certSecretCertificateId"] = {"S": cid if sync else "other"}
    for k, v in extra.items():
        item[k] = {"S": v}
    return item


class _AlreadyExists(ClientError):
    def __init__(self):
        super().__init__({"Error": {"Code": "ResourceAlreadyExistsException", "Message": "x"}},
                         "CreatePolicy")


class FakeIoT:
    class exceptions:  # noqa: N801 - botocore shape
        ResourceAlreadyExistsException = _AlreadyExists

    def __init__(self, *, policies=None, attached=None, status=None, page=None):
        self.policies = {k: [json.dumps(v)] for k, v in (policies or {}).items()}
        self.attached = {k: list(v) for k, v in (attached or {}).items()}
        self.status = status or {}
        self.page = page  # list_attached_policies page size, to force paging
        self.writes: list[tuple] = []

    # policies
    def get_policy(self, policyName):
        if policyName not in self.policies:
            raise _err("ResourceNotFoundException", "GetPolicy")
        return {"policyName": policyName, "policyDocument": self.policies[policyName][-1],
                "defaultVersionId": str(len(self.policies[policyName]))}

    def create_policy(self, policyName, policyDocument):
        if policyName in self.policies:
            raise _AlreadyExists()
        self.writes.append(("create_policy", policyName))
        self.policies[policyName] = [policyDocument]

    def list_policy_versions(self, policyName):
        n = len(self.policies[policyName])
        return {"policyVersions": [{"versionId": str(i + 1), "isDefaultVersion": i == n - 1,
                                    "createDate": i} for i in range(n)]}

    def delete_policy_version(self, policyName, policyVersionId):
        self.writes.append(("delete_policy_version", policyName, policyVersionId))

    def create_policy_version(self, policyName, policyDocument, setAsDefault):
        self.writes.append(("create_policy_version", policyName, setAsDefault))
        self.policies[policyName].append(policyDocument)

    # certificates
    def describe_certificate(self, certificateId):
        st = self.status.get(certificateId, "ACTIVE")
        if st is None:
            raise _err("ResourceNotFoundException", "DescribeCertificate")
        return {"certificateDescription": {"certificateId": certificateId, "status": st}}

    def list_attached_policies(self, target, marker=None):
        names = self.attached.get(target, [])
        if not self.page:
            return {"policies": [{"policyName": n} for n in names]}
        start = int(marker or 0)
        chunk = names[start:start + self.page]
        resp = {"policies": [{"policyName": n} for n in chunk]}
        if start + self.page < len(names):
            resp["nextMarker"] = str(start + self.page)
        return resp

    def attach_principal_policy(self, policyName, principal):
        self.writes.append(("attach_principal_policy", policyName, principal))
        self.attached.setdefault(principal, []).append(policyName)


class FakeDDB:
    def __init__(self, items, page=2):
        self.items, self.page = items, page

    def scan(self, TableName, ExclusiveStartKey=None):
        assert TableName == _TABLE
        start = int(ExclusiveStartKey["i"]) if ExclusiveStartKey else 0
        resp = {"Items": self.items[start:start + self.page]}
        if start + self.page < len(self.items):
            resp["LastEvaluatedKey"] = {"i": str(start + self.page)}
        return resp


class FakeSM:
    def __init__(self, gone=(), deleted=()):
        self.gone, self.deleted = set(gone), set(deleted)

    def describe_secret(self, SecretId):
        vid = SecretId.rsplit("/", 1)[-1].rsplit("-", 1)[0]
        if vid in self.gone:
            raise _err("ResourceNotFoundException", "DescribeSecret")
        return {"ARN": SecretId, **({"DeletedDate": "2026-12-01"} if vid in self.deleted else {})}

    def get_secret_value(self, **_kw):  # pragma: no cover - must never be called
        raise AssertionError("the tool must not read a secret value")


class FakeLogs:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def filter_log_events(self, logGroupName, startTime, filterPattern, nextToken=None):
        self.calls.append((logGroupName, startTime, filterPattern))
        i = int(nextToken or 0)
        resp = {"events": [{"message": m} for m in self.pages[i]]}
        if i + 1 < len(self.pages):
            resp["nextToken"] = str(i + 1)
        return resp


class FakeCFN:
    def __init__(self, names=("cms-staging-iot-IoTLifecycleProcessorAB12-xyz",)):
        self.names = names

    def list_stack_resources(self, StackName):
        assert StackName == f"cms-{_STAGE}-iot"
        res = [{"LogicalResourceId": "IoTAPIFunction1", "ResourceType": "AWS::Lambda::Function",
                "PhysicalResourceId": "api"}]
        res += [{"LogicalResourceId": "IoTLifecycleProcessorAB12", "ResourceType": "AWS::Lambda::Function",
                 "PhysicalResourceId": n} for n in self.names]
        return {"StackResourceSummaries": res}


def _run(fn, **kw):
    lines: list[str] = []
    rc = fn(out=lines.append, **kw)
    return rc, "\n".join(lines)


# Fleet: A in sync (holds scoped), B in sync with an ACTIVE rotation-old cert, C out of sync,
# D no secret, E certificateId absent (None == None), F secret deleted, G secret missing,
# H in sync but certificate INACTIVE.
def _fleet():
    e = _row("VE", "THINGEEEEEEEEEEEE", "e" * 64)
    del e["certificateId"]
    del e["certSecretCertificateId"]
    return [
        _row("VA", "THINGAAAAAAAAAAAA", "a" * 64),
        _row("VB", "THINGBBBBBBBBBBBB", "b" * 64, rotationOldCertificateArn=_arn("b0" * 32)),
        _row("VC", "THINGCCCCCCCCCCCC", "c" * 64, sync=False),
        _row("VD", "THINGDDDDDDDDDDDD", "d" * 64, secret=False),
        e,
        _row("VF", "THINGFFFFFFFFFFFF", "f" * 64),
        _row("VG", "THINGGGGGGGGGGGGG", "9" * 64),
        _row("VH", "THINGHHHHHHHHHHHH", "8" * 64),
    ]


def _fleet_clients(**iot_kw):
    iot_kw.setdefault("status", {"8" * 64: "INACTIVE"})
    return FakeIoT(**iot_kw), FakeDDB(_fleet()), FakeSM(gone={"VG"}, deleted={"VF"})


_EXPECTED_CERTS = {_arn("a" * 64), _arn("b" * 64), _arn("b0" * 32)}


# ── stored-key rule ─────────────────────────────────────────────────────────

def test_stored_key_rule():
    iot, ddb, sm = _fleet_clients()
    certs, counts = sdp.stored_key_certs(ddb, sm, iot, _TABLE)
    assert {a for _t, a in certs} == _EXPECTED_CERTS
    assert dict(certs)["THINGAAAAAAAAAAAA"] == _arn("a" * 64)
    assert counts == {"rows": 8, "stored_key_rows": 3, "skipped_no_secret": 1,
                      "skipped_out_of_sync": 2, "skipped_secret_gone": 2, "inactive": 1}


def test_stored_key_rule_drops_gone_old_cert():
    iot, ddb, sm = _fleet_clients(status={"8" * 64: "INACTIVE", "b0" * 32: None})
    certs, counts = sdp.stored_key_certs(ddb, sm, iot, _TABLE)
    assert {a for _t, a in certs} == {_arn("a" * 64), _arn("b" * 64)}
    assert counts["inactive"] == 2


def test_stored_key_rule_keeps_revin_old_cert():
    """A re-VIN row's ACTIVE oldCertificateArn is in the set: a simulator started before the re-VIN holds it."""
    iot = FakeIoT()
    rows = [_row("VI", "THINGIIIIIIIIIIII", "7" * 64, oldCertificateArn=_arn("71" * 32))]
    certs, counts = sdp.stored_key_certs(FakeDDB(rows), FakeSM(), iot, _TABLE)
    assert {a for _t, a in certs} == {_arn("7" * 64), _arn("71" * 32)}
    assert counts["stored_key_rows"] == 1 and counts["inactive"] == 0


# ── --sweep ─────────────────────────────────────────────────────────────────

def test_sweep_dry_run_writes_nothing_and_names_tails_only():
    iot, ddb, sm = _fleet_clients(attached={_arn("a" * 64): [SCOPED_POLICY_NAME]})
    rc, out = _run(sdp.sweep, iot=iot, ddb=ddb, sm=sm, stage=_STAGE, table=_TABLE, apply=False)
    assert rc == 0
    assert iot.writes == []
    assert f"{SIM_POLICY_NAME} absent: would create" in out
    assert out.count("would attach to cert") == 3
    assert "3 lacked it, 0 attached" in out
    assert "arn:" not in out and "a" * 64 not in out and "THINGA" not in out


def test_sweep_apply_attaches_every_lacking_cert():
    iot, ddb, sm = _fleet_clients(
        attached={_arn("a" * 64): [SCOPED_POLICY_NAME, "other-1", "other-2"],
                  _arn("b" * 64): [SCOPED_POLICY_NAME, SIM_POLICY_NAME]},
        page=1)
    rc, out = _run(sdp.sweep, iot=iot, ddb=ddb, sm=sm, stage=_STAGE, table=_TABLE, apply=True)
    assert rc == 0
    assert ("create_policy", SIM_POLICY_NAME) in iot.writes
    assert json.loads(iot.policies[SIM_POLICY_NAME][-1]) == render_sim_policy(_STAGE)
    attached = {w[2] for w in iot.writes if w[0] == "attach_principal_policy"}
    assert attached == {_arn("a" * 64), _arn("b0" * 32)}
    assert all(w[1] == SIM_POLICY_NAME for w in iot.writes if w[0] == "attach_principal_policy")
    assert "1 already hold the sim policy, 2 lacked it, 2 attached, 0 errors" in out

    # Idempotent: a second run writes nothing.
    iot.writes.clear()
    rc, out = _run(sdp.sweep, iot=iot, ddb=ddb, sm=sm, stage=_STAGE, table=_TABLE, apply=True)
    assert rc == 0 and iot.writes == []
    assert "3 already hold the sim policy, 0 lacked it, 0 attached" in out


def test_sweep_apply_republishes_drifted_sim_policy():
    stale = render_sim_policy(_STAGE)
    stale["Statement"][0]["Resource"].append(_P + "client/*")
    iot, ddb, sm = _fleet_clients(policies={SIM_POLICY_NAME: stale})
    rc, out = _run(sdp.sweep, iot=iot, ddb=ddb, sm=sm, stage=_STAGE, table=_TABLE, apply=True)
    assert rc == 0
    assert ("create_policy_version", SIM_POLICY_NAME, True) in iot.writes
    assert "was drift; now current" in out
    assert json.loads(iot.policies[SIM_POLICY_NAME][-1]) == render_sim_policy(_STAGE)


def test_sweep_apply_counts_attach_errors():
    iot, ddb, sm = _fleet_clients(policies={SIM_POLICY_NAME: render_sim_policy(_STAGE)})

    def boom(**_kw):
        raise _err("AccessDeniedException", "AttachPrincipalPolicy")
    iot.attach_principal_policy = boom
    rc, out = _run(sdp.sweep, iot=iot, ddb=ddb, sm=sm, stage=_STAGE, table=_TABLE, apply=True)
    assert rc == 1
    assert "3 errors" in out and "AccessDeniedException" in out


# ── --check (a) ─────────────────────────────────────────────────────────────

def _all_holding():
    return {a: [SCOPED_POLICY_NAME, SIM_POLICY_NAME] for a in _EXPECTED_CERTS}


def _check(iot, ddb, sm, **kw):
    return _run(sdp.check, iot=iot, ddb=ddb, sm=sm, stage=_STAGE, table=_TABLE, **kw)


def test_check_passes_on_narrow_scoped_and_full_sim_coverage():
    iot, ddb, sm = _fleet_clients(policies={SCOPED_POLICY_NAME: render_device_policy(_STAGE),
                                            SIM_POLICY_NAME: render_sim_policy(_STAGE)},
                                  attached=_all_holding())
    rc, out = _check(iot, ddb, sm, expect_narrow=True)
    assert rc == 0, out
    assert "check (a) PASS" in out and "equals this commit's render_device_policy" in out
    assert iot.writes == []


_WIDEN = ["sim", "client_star", "iot_star", "star_star", "not_resource",
          # security review cycle 1 Suggestion 1 (S5 S1):
          "conn_star", "c_star", "i_star", "upper_case", "not_action", "no_condition",
          "other_condition", "drift_only"]


@pytest.mark.parametrize("widen", _WIDEN)
def test_check_a_fails_wide_scoped_doc_when_expect_narrow(widen):
    doc = render_device_policy(_STAGE)
    if widen == "conn_star":
        doc["Statement"].append({"Effect": "Allow", "Action": "iot:Conn*", "Resource": "*"})
    elif widen == "c_star":
        doc["Statement"].append({"Effect": "Allow", "Action": ["iot:C*"], "Resource": [_P + "client/x"]})
    elif widen == "i_star":
        doc["Statement"].append({"Effect": "Allow", "Action": "i*", "Resource": "*"})
    elif widen == "upper_case":
        doc["Statement"].append({"Effect": "Allow", "Action": "IOT:CONNECT", "Resource": "*"})
    elif widen == "not_action":
        doc["Statement"].append({"Effect": "Allow", "NotAction": "iot:Publish", "Resource": "*"})
    elif widen == "no_condition":
        doc["Statement"][0].pop("Condition")
    elif widen == "other_condition":
        doc["Statement"][0]["Condition"] = {"Bool": {"iot:Connection.Thing.IsAttached": "false"}}
    elif widen == "drift_only":
        doc["Statement"].pop()  # narrow connect, but not this commit's render (OTA offer Deny gone)
        assert sdp.wide_connect_findings(doc, stage=_STAGE) == []
    elif widen == "sim":
        doc = _wide_scoped()
    elif widen == "client_star":
        doc["Statement"][0]["Resource"] = [_P + "client/*"]
    elif widen == "iot_star":
        doc["Statement"].append({"Effect": "Allow", "Action": "iot:*", "Resource": "*"})
    elif widen == "star_star":
        doc["Statement"].append({"Effect": "Allow", "Action": ["*"], "Resource": [_P + "client/x"]})
    else:
        doc["Statement"].append({"Effect": "Allow", "Action": "iot:Connect",
                                 "NotResource": [_P + "client/x"]})
    iot, ddb, sm = _fleet_clients(policies={SCOPED_POLICY_NAME: doc,
                                            SIM_POLICY_NAME: render_sim_policy(_STAGE)},
                                  attached=_all_holding())
    rc, out = _check(iot, ddb, sm, expect_narrow=True)
    assert rc == 1, out
    assert "check (a) FAIL" in out


@pytest.mark.parametrize("doc", [
    {"Effect": "Allow", "Action": "iot:Conn*", "Resource": "*"},
    {"Effect": "Allow", "NotAction": ["iot:Publish"], "Resource": [_P + "client/x"]},
    {"Effect": "Allow", "Action": "*", "Resource": [_P + "client/" + _T]},  # no Condition
], ids=["wildcard", "not_action", "no_condition"])
def test_wide_connect_findings_flags_wildcard_notaction_and_missing_condition(doc):
    full = render_device_policy(_STAGE)
    full["Statement"].append(doc)
    assert sdp.wide_connect_findings(full, stage=_STAGE) != []


@pytest.mark.parametrize("st", [
    {"Effect": "Allow", "NotAction": ["iot:Connect"], "Resource": "*"},
    {"Effect": "Allow", "NotAction": ["iot:C*", "iot:Publish"], "Resource": "*"},
    {"Effect": "Allow", "Action": ["iot:Publish", "iot:Receive"], "Resource": "*"},
    {"Effect": "Deny", "Action": "*", "Resource": "*"},
    {"Effect": "Allow", "NotAction": "iot:Publish", "Resource": [_P + "client/" + _T],
     "Condition": {"Bool": {"iot:Connection.Thing.IsAttached": "true"}}},
], ids=["notaction_connect", "notaction_c_star", "publish_receive", "deny_star", "notaction_narrow"])
def test_wide_connect_findings_does_not_flag_statements_without_wide_connect(st):
    doc = render_device_policy(_STAGE)
    doc["Statement"].append(st)
    assert sdp.wide_connect_findings(doc, stage=_STAGE) == []


def test_check_a_drift_is_info_only_without_expect_narrow():
    doc = render_device_policy(_STAGE)
    doc["Statement"].pop()
    iot, ddb, sm = _fleet_clients(policies={SCOPED_POLICY_NAME: doc,
                                            SIM_POLICY_NAME: render_sim_policy(_STAGE)},
                                  attached=_all_holding())
    rc, out = _check(iot, ddb, sm, expect_narrow=False)
    assert rc == 0, out
    assert "check (a) PASS" in out and "differs from this commit's render_device_policy" in out
    rc, out = _check(iot, ddb, sm, expect_narrow=True)
    assert rc == 1 and "check (a) FAIL" in out and "differs from this commit's" in out


def test_check_a_not_enforced_before_narrowing():
    iot, ddb, sm = _fleet_clients(policies={SCOPED_POLICY_NAME: _wide_scoped(),
                                            SIM_POLICY_NAME: render_sim_policy(_STAGE)},
                                  attached=_all_holding())
    rc, out = _check(iot, ddb, sm, expect_narrow=False)
    assert rc == 0, out
    assert "check (a) not enforced" in out and "differs from" in out


def test_check_a_fails_when_scoped_policy_absent_and_narrow_expected():
    iot, ddb, sm = _fleet_clients(policies={SIM_POLICY_NAME: render_sim_policy(_STAGE)},
                                  attached=_all_holding())
    rc, out = _check(iot, ddb, sm, expect_narrow=True)
    assert rc == 1 and "does not exist" in out


def test_deny_statement_naming_sim_is_still_flagged():
    doc = render_device_policy(_STAGE)
    doc["Statement"].append({"Effect": "Deny", "Action": "iot:Connect",
                             "Resource": [_P + "client/" + _T + "-sim"]})
    assert sdp.wide_connect_findings(doc) == ["statement 6 names a -sim resource"]
    assert sdp.wide_connect_findings(render_device_policy(_STAGE)) == []


# ── --check (b) ─────────────────────────────────────────────────────────────

def test_check_b_fails_when_a_cert_lacks_sim():
    holding = _all_holding()
    holding[_arn("b0" * 32)] = [SCOPED_POLICY_NAME]
    iot, ddb, sm = _fleet_clients(policies={SCOPED_POLICY_NAME: render_device_policy(_STAGE),
                                            SIM_POLICY_NAME: render_sim_policy(_STAGE)},
                                  attached=holding)
    rc, out = _check(iot, ddb, sm, expect_narrow=True)
    assert rc == 1
    assert "check (b) FAIL: 1 of 3" in out
    assert "...b0b0" in out and "arn:" not in out


def test_check_b_fails_when_sim_policy_absent_or_drifted():
    iot, ddb, sm = _fleet_clients(policies={SCOPED_POLICY_NAME: _wide_scoped()},
                                  attached=_all_holding())
    rc, out = _check(iot, ddb, sm, expect_narrow=False)
    assert rc == 1 and f"{SIM_POLICY_NAME} does not exist" in out

    drifted = render_sim_policy(_STAGE)
    drifted["Statement"][0].pop("Condition")
    iot, ddb, sm = _fleet_clients(policies={SCOPED_POLICY_NAME: _wide_scoped(),
                                            SIM_POLICY_NAME: drifted},
                                  attached=_all_holding())
    rc, out = _check(iot, ddb, sm, expect_narrow=False)
    assert rc == 1 and "differs from render_sim_policy" in out


# ── --check (c) ─────────────────────────────────────────────────────────────

def test_sim_things_from_logs_parses_powertools_lines_and_pages():
    logs = FakeLogs([
        ['{"level":"INFO","message":"Connected device: THINGAAAAAAAAAAAA-sim"}'],
        ['{"message":"Connected device: THINGBBBBBBBBBBBB-sim-run7"}',
         '{"message":"Connected device: THINGZZZZZZZZZZZZ-simulator"}',
         '{"message":"Connected device: THINGYYYYYYYYYYYY"}'],
    ])
    things = sdp.sim_things_from_logs(logs, "/aws/lambda/x", 14, now_ms=100 * 86_400_000)
    assert things == {"THINGAAAAAAAAAAAA", "THINGBBBBBBBBBBBB"}
    assert logs.calls[0] == ("/aws/lambda/x", 86 * 86_400_000, '"Connected device" "-sim"')
    assert len(logs.calls) == 2


def test_lifecycle_log_group_needs_exactly_one_function():
    assert sdp.lifecycle_log_group(FakeCFN(), _STAGE) == \
        "/aws/lambda/cms-staging-iot-IoTLifecycleProcessorAB12-xyz"
    with pytest.raises(RuntimeError):
        sdp.lifecycle_log_group(FakeCFN(names=()), _STAGE)


def _c_clients():
    return _fleet_clients(policies={SCOPED_POLICY_NAME: render_device_policy(_STAGE),
                                    SIM_POLICY_NAME: render_sim_policy(_STAGE)},
                          attached=_all_holding())


def test_check_c_passes_when_every_sim_thing_is_covered():
    iot, ddb, sm = _c_clients()
    logs = FakeLogs([['{"message":"Connected device: THINGAAAAAAAAAAAA-sim"}',
                      '{"message":"Connected device: THINGBBBBBBBBBBBB-sim-1"}']])
    rc, out = _check(iot, ddb, sm, expect_narrow=True, logs=logs, cfn=FakeCFN(),
                     sim_client_log_days=14)
    assert rc == 0, out
    assert "check (c) PASS: 2 things" in out


def test_check_c_fails_for_uncovered_sim_thing():
    iot, ddb, sm = _c_clients()
    # C is out of sync (no simulator can get its key); Q is in no row at all.
    logs = FakeLogs([['{"message":"Connected device: THINGCCCCCCCCCCCC-sim"}',
                      '{"message":"Connected device: THINGQQQQQQQQQQQQ-sim-2"}',
                      '{"message":"Connected device: THINGAAAAAAAAAAAA-sim"}']])
    rc, out = _check(iot, ddb, sm, expect_narrow=True, logs=logs, cfn=FakeCFN(),
                     sim_client_log_days=14)
    assert rc == 1
    assert "check (c) FAIL: 2 of 3" in out
    assert "...CCCC" in out and "...QQQQ" in out and "THINGQ" not in out


# ── empty sets (security review cycle 1 Suggestion 3, S5 S3) ────────────────

def _empty_clients(**kw):
    """A stage whose table has no stored-key rows (only a row without a secret)."""
    rows = [_row("VD", "THINGDDDDDDDDDDDD", "d" * 64, secret=False)]
    policies = {SCOPED_POLICY_NAME: render_device_policy(_STAGE),
                SIM_POLICY_NAME: render_sim_policy(_STAGE)}
    policies.update(kw.pop("policies", {}))
    return FakeIoT(policies=policies, **kw), FakeDDB(rows), FakeSM()


def test_check_b_fails_on_zero_stored_key_certs_unless_allow_empty():
    iot, ddb, sm = _empty_clients()
    rc, out = _check(iot, ddb, sm, expect_narrow=True)
    assert rc == 1 and "check (b) FAIL: 0 ACTIVE stored-key certs" in out
    rc, out = _check(iot, ddb, sm, expect_narrow=True, allow_empty=True)
    assert rc == 0, out
    assert "check (b) PASS: 0 ACTIVE" in out


def test_check_c_fails_on_zero_things_seen_unless_allow_empty():
    iot, ddb, sm = _c_clients()
    logs = FakeLogs([['{"message":"Connected device: THINGYYYYYYYYYYYY"}']])
    rc, out = _check(iot, ddb, sm, expect_narrow=True, logs=logs, cfn=FakeCFN(),
                     sim_client_log_days=14)
    assert rc == 1 and "check (c) FAIL: 0 things seen" in out
    assert "check (b) PASS" in out  # only (c) failed
    rc, out = _check(iot, ddb, sm, expect_narrow=True, logs=FakeLogs([[]]), cfn=FakeCFN(),
                     sim_client_log_days=14, allow_empty=True)
    assert rc == 0, out
    assert "check (c) PASS: 0 things" in out


@pytest.mark.parametrize("apply", [True, False])
def test_publish_scoped_refuses_on_empty_stored_key_set(apply):
    iot, ddb, sm = _empty_clients(policies={SCOPED_POLICY_NAME: _wide_scoped()})
    rc, out = _run(sdp.publish_scoped, iot=iot, ddb=ddb, sm=sm, stage=_STAGE, table=_TABLE, apply=apply)
    assert rc == 1 and "REFUSED: 0 ACTIVE stored-key certs" in out
    assert iot.writes == []
    assert json.loads(iot.policies[SCOPED_POLICY_NAME][-1]) == _wide_scoped()


def test_publish_scoped_allow_empty_publishes_on_empty_set():
    iot, ddb, sm = _empty_clients(policies={SCOPED_POLICY_NAME: _wide_scoped()})
    rc, out = _run(sdp.publish_scoped, iot=iot, ddb=ddb, sm=sm, stage=_STAGE, table=_TABLE,
                   apply=True, allow_empty=True)
    assert rc == 0, out
    assert json.loads(iot.policies[SCOPED_POLICY_NAME][-1]) == render_device_policy(_STAGE)


# ── main(): guards, account check, Stubber-backed dry run ───────────────────

@pytest.fixture
def _guard_cleanup():
    yield
    readonly_guard._uninstall_process_guard_for_tests()


def _stubbed(service):
    c = boto3.session.Session(aws_access_key_id="x", aws_secret_access_key="x",
                              region_name="us-west-2").client(service)
    return c, Stubber(c)


class _Session:
    def __init__(self, clients):
        self.clients = clients

    def client(self, svc):
        return self.clients[svc]


def _main(argv, clients):
    buf_out, buf_err = io.StringIO(), io.StringIO()
    with redirect_stdout(buf_out), redirect_stderr(buf_err):
        rc = sdp.main(argv, session_factory=lambda region_name: _Session(clients))
    return rc, buf_out.getvalue() + buf_err.getvalue()


def test_main_dry_run_sweep_makes_only_reads(_guard_cleanup):
    iot, iot_s = _stubbed("iot")
    ddb, ddb_s = _stubbed("dynamodb")
    sm, sm_s = _stubbed("secretsmanager")
    sts, sts_s = _stubbed("sts")
    cid = "a" * 64
    row = _row("VA", "THINGAAAAAAAAAAAA", cid)
    sts_s.add_response("get_caller_identity", {"Account": _ACCOUNT, "Arn": f"arn:aws:iam::{_ACCOUNT}:user/tester", "UserId": "AIDTESTUSER"})
    iot_s.add_response("get_policy", {"policyName": SIM_POLICY_NAME,
                                      "policyDocument": json.dumps(render_sim_policy(_STAGE))},
                       {"policyName": SIM_POLICY_NAME})
    ddb_s.add_response("scan", {"Items": [row]}, {"TableName": _TABLE})
    sm_s.add_response("describe_secret", {"ARN": row["certSecretArn"]["S"]},
                      {"SecretId": row["certSecretArn"]["S"]})
    iot_s.add_response("describe_certificate",
                       {"certificateDescription": {"certificateId": cid, "status": "ACTIVE"}},
                       {"certificateId": cid})
    iot_s.add_response("list_attached_policies", {"policies": [{"policyName": SCOPED_POLICY_NAME}]},
                       {"target": _arn(cid)})
    with iot_s, ddb_s, sm_s, sts_s:
        rc, out = _main(["--stage", _STAGE, "--region", "us-west-2", "--sweep"],
                        {"iot": iot, "dynamodb": ddb, "secretsmanager": sm, "sts": sts})
        assert readonly_guard.process_guard_installed()
        with pytest.raises(readonly_guard.ReadOnlyViolation):
            iot.attach_principal_policy(policyName=SIM_POLICY_NAME, principal=_arn(cid))
    assert rc == 0, out
    assert "would attach to cert ...aaaa" in out and "1 lacked it, 0 attached" in out
    iot_s.assert_no_pending_responses()


def test_main_check_exit_code(_guard_cleanup):
    iot, ddb, sm = _c_clients()
    sts = type("S", (), {"get_caller_identity": lambda self: {"Account": _ACCOUNT}})()
    rc, out = _main(["--stage", _STAGE, "--region", "us-west-2", "--check", "--expect-narrow"],
                    {"iot": iot, "dynamodb": ddb, "secretsmanager": sm, "sts": sts})
    assert rc == 0, out
    iot.attached[_arn("a" * 64)] = [SCOPED_POLICY_NAME]
    rc, out = _main(["--stage", _STAGE, "--region", "us-west-2", "--check"],
                    {"iot": iot, "dynamodb": ddb, "secretsmanager": sm, "sts": sts})
    assert rc == 1


class _DeniedSM(FakeSM):
    """DescribeSecret is AccessDenied for the listed vehicles (a missing permission)."""

    def __init__(self, denied):
        super().__init__()
        self.denied = set(denied)

    def describe_secret(self, SecretId):
        if SecretId.rsplit("/", 1)[-1].rsplit("-", 1)[0] in self.denied:
            raise _err("AccessDeniedException", "DescribeSecret")
        return super().describe_secret(SecretId)


_STS = type("S", (), {"get_caller_identity": lambda self: {"Account": _ACCOUNT}})()


@pytest.mark.parametrize("mode", ["--sweep", "--publish-scoped", "--check"])
def test_main_describe_secret_access_denied_exits_1(mode, _guard_cleanup):
    """Security review cycle 1 Suggestion 2 (S5 S2): an AccessDenied is not "secret gone".

    Only VB's secret is denied, so a tool that skipped it (mutant M16) would still find A's
    certificate, pass every mode and exit 0.
    """
    iot, ddb, _sm = _publish_clients()
    iot.policies[SCOPED_POLICY_NAME] = [json.dumps(render_device_policy(_STAGE))]
    rc, out = _main(["--stage", _STAGE, "--region", "us-west-2", mode],
                    {"iot": iot, "dynamodb": ddb, "secretsmanager": _DeniedSM({"VB"}), "sts": _STS})
    assert rc == 1, out
    assert "ERROR: DescribeSecret: AccessDeniedException" in out
    assert iot.writes == []


def test_main_allow_empty_reaches_check_and_publish_scoped(_guard_cleanup):
    for mode in ("--check", "--publish-scoped"):
        iot, ddb, sm = _empty_clients()
        clients = {"iot": iot, "dynamodb": ddb, "secretsmanager": sm, "sts": _STS}
        rc, out = _main(["--stage", _STAGE, "--region", "us-west-2", mode], clients)
        assert rc == 1, (mode, out)
        rc, out = _main(["--stage", _STAGE, "--region", "us-west-2", mode, "--allow-empty"], clients)
        assert rc == 0, (mode, out)


def test_main_apply_needs_matching_account(_guard_cleanup):
    sts = type("S", (), {"get_caller_identity": lambda self: {"Account": _ACCOUNT}})()
    rc, out = _main(["--stage", _STAGE, "--region", "us-west-2", "--sweep", "--apply"], {"sts": sts})
    assert rc == 2 and "needs --account-id" in out
    rc, out = _main(["--stage", _STAGE, "--region", "us-west-2", "--sweep", "--apply",
                     "--account-id", "999999" + "999999"], {"sts": sts})
    assert rc == 2 and "REFUSED" in out and _ACCOUNT not in out


@pytest.mark.parametrize("argv", [
    ["--stage", "s", "--region", "r"],
    ["--stage", "s", "--region", "r", "--sweep", "--check"],
    ["--stage", "s", "--region", "r", "--check", "--apply"],
    ["--stage", "s", "--region", "r", "--sweep", "--expect-narrow"],
    ["--stage", "s", "--region", "r", "--sweep", "--allow-empty"],
    ["--stage", "s", "--region", "r", "--check", "--sim-client-log-days", "0"],
    ["--region", "r", "--check"],
])
def test_main_rejects_bad_arguments(argv):
    with pytest.raises(SystemExit) as exc, redirect_stderr(io.StringIO()):
        sdp.main(argv, session_factory=lambda **_: pytest.fail("no session on bad args"))
    assert exc.value.code == 2


def test_main_apply_installs_allowlist_guard_before_any_client(monkeypatch):
    """--sweep --apply runs under the allowlist guard of exactly APPLY_WRITES; no session before it."""
    calls = []

    class _Stop(Exception):
        pass

    def _record(allowed):
        calls.append(frozenset(allowed))
        raise _Stop

    monkeypatch.setattr(readonly_guard, "install_allowlist_guard", _record)
    monkeypatch.setattr(readonly_guard, "install_process_guard",
                        lambda *a, **k: pytest.fail("apply must not use the read-only guard"))
    with pytest.raises(_Stop):
        sdp.main(["--stage", _STAGE, "--region", "us-west-2", "--sweep", "--apply",
                  "--account-id", _ACCOUNT],
                 session_factory=lambda **_: pytest.fail("session created before the guard"))
    assert calls == [frozenset({"CreatePolicy", "CreatePolicyVersion", "DeletePolicyVersion",
                                "AttachPrincipalPolicy"})]


# ── --publish-scoped ────────────────────────────────────────────────────────

def _publish_clients(sim_on_all=True, sim_doc=True, sim_drift=False):
    holders = {a: [SCOPED_POLICY_NAME] + ([SIM_POLICY_NAME] if sim_on_all else []) for a in _EXPECTED_CERTS}
    if not sim_on_all:
        holders[_arn("a" * 64)].append(SIM_POLICY_NAME)  # one of three holds it
    policies = {SCOPED_POLICY_NAME: _wide_scoped()}
    if sim_doc:
        policies[SIM_POLICY_NAME] = render_sim_policy(_STAGE)
    if sim_drift:  # an older sim document without -sim-* (e.g. published by another branch)
        drifted = render_sim_policy(_STAGE)
        drifted["Statement"][0]["Resource"] = drifted["Statement"][0]["Resource"][:1]
        policies[SIM_POLICY_NAME] = drifted
    return _fleet_clients(policies=policies, attached=holders)


def test_publish_scoped_apply_narrows_when_every_stored_key_cert_holds_sim():
    iot, ddb, sm = _publish_clients()
    rc, out = _run(sdp.publish_scoped, iot=iot, ddb=ddb, sm=sm, stage=_STAGE, table=_TABLE, apply=True)
    assert rc == 0, out
    assert json.loads(iot.policies[SCOPED_POLICY_NAME][-1]) == render_device_policy(_STAGE)
    assert ("create_policy_version", SCOPED_POLICY_NAME, True) in iot.writes
    assert not [w for w in iot.writes if w[0] == "attach_principal_policy"]


def test_publish_scoped_dry_run_writes_nothing():
    iot, ddb, sm = _publish_clients()
    rc, out = _run(sdp.publish_scoped, iot=iot, ddb=ddb, sm=sm, stage=_STAGE, table=_TABLE, apply=False)
    assert rc == 0 and iot.writes == [] and "would publish the narrowed document" in out


@pytest.mark.parametrize("apply", [True, False])
@pytest.mark.parametrize("kw", [{"sim_on_all": False}, {"sim_doc": False}, {"sim_drift": True}])
def test_publish_scoped_refuses_before_sim_coverage(kw, apply):
    iot, ddb, sm = _publish_clients(**kw)
    rc, out = _run(sdp.publish_scoped, iot=iot, ddb=ddb, sm=sm, stage=_STAGE, table=_TABLE, apply=apply)
    assert rc == 1 and "REFUSED" in out
    assert iot.writes == []
    assert json.loads(iot.policies[SCOPED_POLICY_NAME][-1]) == _wide_scoped()


def test_main_publish_scoped_apply_guard_has_no_attach(monkeypatch):
    calls = []

    class _Stop(Exception):
        pass

    def _record(allowed):
        calls.append(frozenset(allowed))
        raise _Stop

    monkeypatch.setattr(readonly_guard, "install_allowlist_guard", _record)
    with pytest.raises(_Stop):
        sdp.main(["--stage", _STAGE, "--region", "us-west-2", "--publish-scoped", "--apply",
                  "--account-id", _ACCOUNT],
                 session_factory=lambda **_: pytest.fail("session created before the guard"))
    assert calls == [frozenset({"CreatePolicy", "CreatePolicyVersion", "DeletePolicyVersion"})]
