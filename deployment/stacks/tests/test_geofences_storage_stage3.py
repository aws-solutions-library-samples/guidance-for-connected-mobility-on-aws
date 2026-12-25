# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guard for the geofences table and the engine's fence read (spec 2026-12-12-geofencing D2, D5,
S15; decisions 28, 31). Task T3.6.

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_geofences_storage_stage3.py -q

Pins:
  - `fleetId-index` (PK fleetId) added next to `vehicleId-index`; table logical id and name unchanged
    (an additive GSI, no replacement).
  - S15 resource policy: absent by default (decision 31: GSI deploy first), and with
    GEOFENCES_WRITE_POLICY=true in the stage env file (or a context that agrees) a Deny on every write action for every principal except the commands
    Lambda role (the temporary SSO operator exemption was removed at T6.3).
  - engine role: `dynamodb:Scan` on the exact geofences base table ARN (not /index/*, not a glob), and
    no write action on the geofences table.

Mutations (T3.6): engine Scan on `table/*` or `/index/*` -> test_engine_scan_is_the_exact_base_table_arn
fails; drop the commands role from the policy -> test_policy_principals fails; policy on by default ->
test_policy_off_by_default fails.
"""
from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from aws_cdk import App, Environment, Stack  # noqa: E402
from aws_cdk import aws_dynamodb as dynamodb  # noqa: E402
from aws_cdk import aws_ec2 as ec2  # noqa: E402

_STAGE = "staging"
_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_TABLE = f"cms-{_STAGE}-storage-geofences"
_TABLE_ARN = {"Fn::Sub": "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/" + _TABLE}
_COMMANDS_ROLE = {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/"
                             f"cms-{_STAGE}-commands-CommandsApiServiceRole*"}
_WRITE_ACTIONS = {
    "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem",
    "dynamodb:PartiQLInsert", "dynamodb:PartiQLUpdate", "dynamodb:PartiQLDelete",
}


def _synth_storage(context: dict | None = None, stage_file: dict | None = None) -> dict:
    """Synth storage. *stage_file* stands in for deployment/config/<stage>.env (default: no values), so
    these pins don't move when T6.2 flips GEOFENCES_WRITE_POLICY in the real staging.env."""
    from unittest import mock  # noqa: PLC0415

    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    calls: list = []

    def _fake_stage_env_values(stage, keys, repo_root=None):
        calls.append((stage, keys))
        return {k: v for k, v in (stage_file or {}).items() if k in keys}

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "AWS_REGION")}
    os.environ.update({"DEPLOYMENT_STAGE": _STAGE, "AWS_REGION": _REGION})
    try:
        with mock.patch("aspects.provisioning_guards._stage_env_values", _fake_stage_env_values):
            app = App(context=context or {})
            name = f"cms-{_STAGE}-storage"
            StorageStack(app, name, env=Environment(account=_ACCOUNT, region=_REGION))
            template = json.loads(json.dumps(app.synth().get_stack_by_name(name).template))
        _LAST_STAGE_FILE_CALLS[:] = calls
        return template
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


_LAST_STAGE_FILE_CALLS: list = []


@pytest.fixture(scope="module")
def storage_default() -> dict:
    return _synth_storage()


@pytest.fixture(scope="module")
def storage_policy_on() -> dict:
    return _synth_storage({"geofencesWritePolicy": "true"})


def _geofences(template: dict) -> tuple[str, dict]:
    found = [(lid, r) for lid, r in template["Resources"].items()
             if r.get("Type") == "AWS::DynamoDB::Table" and r["Properties"].get("TableName") == _TABLE]
    assert len(found) == 1, found
    return found[0]


# ── storage: GSI, no replacement ──────────────────────────────────────────────

def test_fleet_id_index_added(storage_default):
    _, table = _geofences(storage_default)
    gsis = {g["IndexName"]: g for g in table["Properties"]["GlobalSecondaryIndexes"]}
    assert set(gsis) == {"vehicleId-index", "fleetId-index"}
    assert gsis["fleetId-index"]["KeySchema"] == [{"AttributeName": "fleetId", "KeyType": "HASH"}]
    assert gsis["vehicleId-index"]["KeySchema"] == [{"AttributeName": "vehicleId", "KeyType": "HASH"}]
    attrs = {a["AttributeName"]: a["AttributeType"] for a in table["Properties"]["AttributeDefinitions"]}
    assert attrs["fleetId"] == "S"


def test_table_logical_id_and_key_unchanged(storage_default):
    """The logical id the deployed stack holds. A change would make CloudFormation replace the table."""
    lid, table = _geofences(storage_default)
    assert lid.startswith("GeofencesTable"), lid
    assert table["Properties"]["KeySchema"] == [{"AttributeName": "geofenceId", "KeyType": "HASH"}]
    assert table.get("DeletionPolicy") == "Retain"


# ── storage: S15 resource policy ──────────────────────────────────────────────

def test_policy_off_by_default(storage_default):
    """Decision 31: the GSI deploy goes out alone; the policy is the second deploy."""
    _, table = _geofences(storage_default)
    assert "ResourcePolicy" not in table["Properties"]


def _policy_statements(template) -> list:
    _, table = _geofences(template)
    return table["Properties"]["ResourcePolicy"]["PolicyDocument"]["Statement"]


def test_policy_denies_every_write(storage_policy_on):
    stmts = _policy_statements(storage_policy_on)
    assert len(stmts) == 1
    s = stmts[0]
    assert s["Effect"] == "Deny"
    assert s["Principal"] == {"AWS": "*"}
    assert set(s["Action"]) == _WRITE_ACTIONS
    assert s["Resource"] == _TABLE_ARN


def test_policy_principals(storage_policy_on):
    """Only the commands Lambda role writes fences. The temporary D10 SSO operator exemption was removed at
    T6.3 after the staging migration (prompt 264); the SSO pattern must not come back."""
    s = _policy_statements(storage_policy_on)[0]
    assert s["Condition"] == {"ArnNotLike": {"aws:PrincipalArn": [_COMMANDS_ROLE]}}
    assert "sso.amazonaws.com" not in json.dumps(s)


def test_policy_on_keeps_the_table(storage_default, storage_policy_on):
    lid_a, _ = _geofences(storage_default)
    lid_b, _ = _geofences(storage_policy_on)
    assert lid_a == lid_b


# ── flink: engine role reads fences, never writes ─────────────────────────────

@pytest.fixture(scope="module")
def engine_statements() -> list:
    from stacks.flink_stack import FlinkStack  # noqa: PLC0415

    env = Environment(account=_ACCOUNT, region=_REGION)
    app = App()
    net = Stack(app, "cms-test-msk", env=env)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    storage = Stack(app, "cms-test-storage", env=env)
    pk = dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING)
    tables = {k: dynamodb.Table(storage, k, table_name=f"cms-test-storage-{k}", partition_key=pk)
              for k in ("vehicles", "fleet_enrollment", "maintenance_events", "safety_events",
                        "telemetry", "trips")}
    flink = FlinkStack(app, "cms-test-flink", storage_tables=tables,
                       msk_stack=SimpleNamespace(vpc=vpc, msk_security_group=sg,
                                                 redis_endpoint="redis.test:6379"),
                       env=env)
    t = json.loads(json.dumps(app.synth().get_stack_by_name("cms-test-flink").template))
    roles = [lid for lid, r in t["Resources"].items() if r["Type"] == "AWS::IAM::Role"
             and "critical-event-engine" in json.dumps(r["Properties"].get("RoleName", ""))]
    assert len(roles) == 1
    out = []
    for r in t["Resources"].values():
        if r["Type"] == "AWS::IAM::Policy" and any(x.get("Ref") == roles[0] for x in r["Properties"]["Roles"]):
            out.extend(r["Properties"]["PolicyDocument"]["Statement"])
    return out


def _as_list(v):
    return v if isinstance(v, list) else [v]


_ENGINE_TABLE = "cms-test-storage-geofences"
_ENGINE_BASE_ARN = {"Fn::Sub": "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
                               + _ENGINE_TABLE}


def test_engine_scan_is_the_exact_base_table_arn(engine_statements):
    scans = [s for s in engine_statements if s.get("Sid") == "CeGeofencesScan"]
    assert len(scans) == 1
    s = scans[0]
    assert s["Effect"] == "Allow"
    assert _as_list(s["Action"]) == ["dynamodb:Scan"]
    assert _as_list(s["Resource"]) == [_ENGINE_BASE_ARN], "exact base ARN: not /index/*, not table/*, not *"


def test_engine_has_no_geofences_write(engine_statements):
    for s in engine_statements:
        if "geofences" not in json.dumps(s.get("Resource")) and s.get("Resource") != "*":
            continue
        assert not (set(_as_list(s["Action"])) & _WRITE_ACTIONS), s



# ── Every deploy delivers `geofencesWritePolicy` (prompt 251 landing; review landing c1 Critical) ──
#
# Once T6.2 turns the S15 policy on, any deploy that synths cms-<stage>-storage without the key
# would synth it OFF and remove the policy with a successful deploy. `cdk deploy X` without
# `--exclusively` also deploys X's dependency stacks, and storage is a dependency of ui and flink, so
# naming storage on the deploy line is not the test. The key therefore rides GUARD_CTX_FLAGS, which
# every `cdk deploy` / `cdk synth` command in the Makefile carries (pinned below), read from
# GEOFENCES_WRITE_POLICY in the stage env file (unset = false). phase1 also passes it inline
# (GF_CTX_FLAGS, same source) because main's context-threading lint reads only recipe text.
# Mutations (prompt 251): key dropped from GUARD_CTX_FLAGS -> test_guard_flags_carry_the_policy_key
# fails; $(GUARD_CTX_FLAGS) dropped from deploy-flink -> test_every_cdk_command_carries_guard_flags
# fails; default true -> test_guard_flags_carry_the_policy_key fails; a non-boolean value accepted ->
# test_policy_value_must_be_boolean fails.

import re  # noqa: E402

_DEPLOYMENT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _makefile() -> str:
    return open(os.path.join(_DEPLOYMENT_DIR, "Makefile"), encoding="utf-8").read()


def _guard_ctx_flags() -> str:
    lines = [l for l in _makefile().splitlines() if l.startswith("GUARD_CTX_FLAGS :=")]
    assert len(lines) == 1
    return lines[0]


def _cdk_commands() -> list[str]:
    """Every logical (backslash-joined) recipe command that runs `cdk deploy` or `cdk synth`."""
    text = _makefile().replace("\\\n", " ")
    out = []
    for line in text.splitlines():
        if not line.startswith("\t"):
            continue
        body = line.strip()
        if body.startswith(("@#", "#", "@echo", "echo")):
            continue
        # cdk_deploy_flink_checked.sh runs `cdk synth` and `cdk deploy` with the args after its `--`
        # (spec 2026-12-21-flink-code-pins), so it counts as a cdk command.
        if re.search(r"(^|[;&|]\s*|\s)cdk (deploy|synth|\$\(CDK_VERB\))\s|cdk_deploy_flink_checked\.sh\s", body):
            out.append(body)
    return out


def test_guard_flags_carry_the_policy_key():
    g = _guard_ctx_flags()
    assert "gwp=$$(sed -n 's/^GEOFENCES_WRITE_POLICY=//p' \"$$cfg\" 2>/dev/null);" in g
    # Only true/false reach the recipe shell; anything else becomes `invalid`, which fails synth.
    assert "if [ -z \"$$gwp\" ]; then gwp=false; elif [ \"$$gwp\" != true ] && [ \"$$gwp\" != false ]; then gwp=invalid; fi;" in g
    assert 'flags="$$flags -c geofencesWritePolicy=$$gwp";' in g


def test_every_cdk_command_carries_guard_flags():
    cmds = _cdk_commands()
    assert len(cmds) >= 15, f"parser found only {len(cmds)} cdk commands"
    missing = [c[:120] for c in cmds if "$(GUARD_CTX_FLAGS)" not in c]
    assert not missing, missing
    assert any(("cdk deploy" in c or "cdk_deploy_flink_checked.sh" in c) and "-flink" in c for c in cmds)


def test_phase1_inline_flag_reads_the_same_env_line():
    m = _makefile()
    start = m.index("\nphase1:")
    recipe = m[start:m.index("\n\n", start + 1)]
    assert "_gwp=$$(sed -n 's/^GEOFENCES_WRITE_POLICY=//p' \"$$_cfg\")" in recipe
    assert "if [ -z \"$$_gwp\" ]; then _gwp=false; elif [ \"$$_gwp\" != true ] && [ \"$$_gwp\" != false ]; then _gwp=invalid; fi;" in recipe
    assert 'GF_CTX_FLAGS="-c geofencesWritePolicy=$$_gwp"' in recipe
    deploy = [l for l in recipe.splitlines() if "cdk deploy cms-$(DEPLOYMENT_STAGE)-storage" in l]
    assert len(deploy) == 1 and "$$GF_CTX_FLAGS" in deploy[0]


def test_staging_env_names_the_policy_switch():
    env = open(os.path.join(_DEPLOYMENT_DIR, "config", "staging.env"), encoding="utf-8").read()
    lines = [l for l in env.splitlines() if l.startswith("GEOFENCES_WRITE_POLICY=")]
    assert lines == ["GEOFENCES_WRITE_POLICY=true"]


@pytest.mark.parametrize("value", ["yes", "1", "on", "tru"])
def test_policy_value_must_be_boolean(value):
    with pytest.raises(ValueError, match="geofencesWritePolicy"):
        _synth_storage({"geofencesWritePolicy": value})


def test_policy_value_tolerates_case_and_space():
    t = _synth_storage({"geofencesWritePolicy": " TRUE "})
    _, table = _geofences(t)
    assert table["Properties"].get("ResourcePolicy")


# The stage env file decides; a bare `cdk deploy` passes no context (prompt 251, ad-hoc deploy scripts), and a
# context value may only agree with the file (security review landing c1 W1).
# Mutations: file read removed -> test_stage_file_true_turns_policy_on fails; cross-check removed ->
# test_context_disagreeing_with_stage_file_fails_synth fails; context ignored ->
# test_context_agreeing_with_stage_file_or_alone_decides fails; Makefile case dropped -> test_guard_flags_carry_
# the_policy_key fails.

def test_stage_file_true_turns_policy_on():
    t = _synth_storage(stage_file={"GEOFENCES_WRITE_POLICY": "true"})
    _, table = _geofences(t)
    assert table["Properties"].get("ResourcePolicy")
    assert _LAST_STAGE_FILE_CALLS == [(_STAGE, ("GEOFENCES_WRITE_POLICY",))]


def test_stage_file_false_or_absent_keeps_policy_off():
    for sf in ({"GEOFENCES_WRITE_POLICY": "false"}, {}):
        _, table = _geofences(_synth_storage(stage_file=sf))
        assert "ResourcePolicy" not in table["Properties"]


def test_context_disagreeing_with_stage_file_fails_synth():
    # security review landing c1 W1: a frozen `-c geofencesWritePolicy=false` must not drop the policy.
    for ctx, sf in (("false", "true"), ("true", "false")):
        with pytest.raises(ValueError, match="disagrees"):
            _synth_storage({"geofencesWritePolicy": ctx}, {"GEOFENCES_WRITE_POLICY": sf})


def test_context_agreeing_with_stage_file_or_alone_decides():
    _, table = _geofences(_synth_storage({"geofencesWritePolicy": "TRUE"}, {"GEOFENCES_WRITE_POLICY": "true"}))
    assert table["Properties"].get("ResourcePolicy")
    _, table = _geofences(_synth_storage({"geofencesWritePolicy": "false"}, {"GEOFENCES_WRITE_POLICY": "false"}))
    assert "ResourcePolicy" not in table["Properties"]
    _, table = _geofences(_synth_storage({"geofencesWritePolicy": "true"}, {}))
    assert table["Properties"].get("ResourcePolicy")


def test_makefile_invalid_marker_fails_synth():
    with pytest.raises(ValueError, match="geofencesWritePolicy"):
        _synth_storage({"geofencesWritePolicy": "invalid"}, {})


def test_stage_file_bad_value_refused():
    with pytest.raises(ValueError, match="geofencesWritePolicy"):
        _synth_storage(stage_file={"GEOFENCES_WRITE_POLICY": "yes"})


# The Makefile's sed and _stage_env_values must read the same value (review landing c2 S1): the key appears
# at most once per env file, as a plain `GEOFENCES_WRITE_POLICY=true|false` line, with no comment or quotes.

def test_env_files_carry_the_key_in_one_plain_form():
    cfg = os.path.join(_DEPLOYMENT_DIR, "config")
    for name in sorted(os.listdir(cfg)):
        if not name.endswith(".env"):
            continue
        text = open(os.path.join(cfg, name), encoding="utf-8").read()
        hits = [l for l in text.splitlines() if "GEOFENCES_WRITE_POLICY" in l and not l.lstrip().startswith("#")]
        assert len(hits) <= 1, (name, hits)
        for l in hits:
            assert re.fullmatch(r"GEOFENCES_WRITE_POLICY=(true|false)", l), (name, l)


def test_empty_context_falls_back_to_stage_file():
    _, table = _geofences(_synth_storage({"geofencesWritePolicy": ""}, {"GEOFENCES_WRITE_POLICY": "true"}))
    assert table["Properties"].get("ResourcePolicy")
