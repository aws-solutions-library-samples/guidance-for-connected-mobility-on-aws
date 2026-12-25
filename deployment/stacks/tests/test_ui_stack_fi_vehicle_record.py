# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for FleetIntelligenceVehicleRecordPolicy and env vars (G8 task 8.1).

Design: .kiro/specs/2026-10-22-vehicle-data-consistency/g8/design.md
        § "New grants (ui_stack.py)"

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_vehicle_record.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _d in (str(_HERE.parent), str(_HERE.parent.parent)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import pytest

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"
_STORAGE = f"cms-{_STAGE}-storage"
_SNAPSHOT_TABLE = f"{_STORAGE}-vehicle-snapshot"
_LIVE_PLAN_TABLE = f"{_STORAGE}-live-plan"
_TELEMETRY_TABLE = f"{_STORAGE}-telemetry"
_CAMPAIGNS_TABLE = f"cms-{_STAGE}-campaigns"
_MODEL_MANIFEST_TABLE = f"cms-{_STAGE}-model-manifest"


@pytest.fixture(scope="module")
def ui_template():
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    app = App(context={})
    UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
    raw = app.synth().get_stack_by_name(_UI_STACK).template
    return json.loads(json.dumps(raw))


def _resolve(node):
    if isinstance(node, dict):
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p) for p in parts)
        if "Ref" in node:
            known = {"AWS::Partition": "aws", "AWS::AccountId": _ACCOUNT,
                     "AWS::Region": _REGION}
            return known.get(node["Ref"], f"{{Ref:{node['Ref']}}}")
        return {k: _resolve(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve(p) for p in node]
    return node


def _as_set(node) -> set:
    r = _resolve(node)
    return {r} if isinstance(r, str) else set(r)


def _vrp_stmts(template) -> list[dict]:
    """Statements from FleetIntelligenceVehicleRecordPolicy."""
    for k, v in template["Resources"].items():
        if v["Type"] == "AWS::IAM::ManagedPolicy" and "VehicleRecord" in k:
            return v["Properties"]["PolicyDocument"]["Statement"]
    raise KeyError("FleetIntelligenceVehicleRecordPolicy not found; keys: "
                   + str([k for k, v in template["Resources"].items()
                          if v["Type"] == "AWS::IAM::ManagedPolicy"]))


def _sid(stmts: list[dict], sid: str) -> dict:
    matches = [s for s in stmts if s.get("Sid") == sid]
    assert len(matches) == 1, (
        f"Sid={sid!r}: found {len(matches)}; "
        f"sids={sorted(s.get('Sid') for s in stmts)}"
    )
    return matches[0]


def _arn(resource_name: str) -> str:
    return f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{resource_name}"


def _fi_env(template) -> dict:
    for k, v in template["Resources"].items():
        if v["Type"] == "AWS::Lambda::Function" and "FleetIntelligenceFunction" in k:
            return v["Properties"]["Environment"]["Variables"]
    raise KeyError("FleetIntelligenceFunction not found")


# ---------------------------------------------------------------------------
# VehicleSnapshotGetItem
# ---------------------------------------------------------------------------

class TestVehicleSnapshotGetItem:
    """GetItem on snapshot table only — no index, no condition."""

    def test_exact_actions(self, ui_template) -> None:
        """Exactly GetItem.  Mutation: add Query → fails."""
        st = _sid(_vrp_stmts(ui_template), "VehicleSnapshotGetItem")
        assert _as_set(st["Action"]) == {"dynamodb:GetItem"}

    def test_exact_resource_no_index(self, ui_template) -> None:
        """Base table ARN only — no /index/*.
        Mutation: widen to table/* → resource set contains extra entry → fails."""
        st = _sid(_vrp_stmts(ui_template), "VehicleSnapshotGetItem")
        assert _as_set(st["Resource"]) == {_arn(_SNAPSHOT_TABLE)}

    def test_no_condition(self, ui_template) -> None:
        st = _sid(_vrp_stmts(ui_template), "VehicleSnapshotGetItem")
        assert not st.get("Condition"), f"unexpected Condition: {st.get('Condition')}"


# ---------------------------------------------------------------------------
# LivePlanRosterGetItem
# ---------------------------------------------------------------------------

class TestLivePlanRosterGetItem:
    """GetItem on live-plan table, LeadingKeys = ["roster"]."""

    def test_exact_actions(self, ui_template) -> None:
        st = _sid(_vrp_stmts(ui_template), "LivePlanRosterGetItem")
        assert _as_set(st["Action"]) == {"dynamodb:GetItem"}

    def test_exact_resource_base_table_only(self, ui_template) -> None:
        """Base table only — no /index/*.
        Mutation: widen to table/* → fails."""
        st = _sid(_vrp_stmts(ui_template), "LivePlanRosterGetItem")
        assert _as_set(st["Resource"]) == {_arn(_LIVE_PLAN_TABLE)}

    def test_leading_keys_condition_exact(self, ui_template) -> None:
        """ForAllValues:StringEquals dynamodb:LeadingKeys = ["roster"].
        Mutation: drop condition → fails.  Mutation: change to ["*"] → fails."""
        st = _sid(_vrp_stmts(ui_template), "LivePlanRosterGetItem")
        cond = _resolve(st.get("Condition", {}))
        got = cond.get("ForAllValues:StringEquals", {}).get("dynamodb:LeadingKeys")
        assert got == ["roster"], f"LeadingKeys condition: {cond}"


# ---------------------------------------------------------------------------
# TelemetryLatestQuery
# ---------------------------------------------------------------------------

class TestTelemetryLatestQuery:
    """Query on telemetry base table, attribute + select conditions."""

    def test_exact_actions(self, ui_template) -> None:
        st = _sid(_vrp_stmts(ui_template), "TelemetryLatestQuery")
        assert _as_set(st["Action"]) == {"dynamodb:Query"}

    def test_base_table_only_no_index(self, ui_template) -> None:
        """Base table ARN only — no /index/*.
        Mutation: widen to table/* → fails."""
        st = _sid(_vrp_stmts(ui_template), "TelemetryLatestQuery")
        assert _as_set(st["Resource"]) == {_arn(_TELEMETRY_TABLE)}

    def test_attributes_condition_exact(self, ui_template) -> None:
        """ForAllValues:StringEquals dynamodb:Attributes = {vehicleId, timestamp, source}.
        Mutation: drop condition → fails.  Mutation: add 'gpsPosition' → fails."""
        st = _sid(_vrp_stmts(ui_template), "TelemetryLatestQuery")
        cond = _resolve(st.get("Condition", {}))
        got = set(cond.get("ForAllValues:StringEquals", {}).get("dynamodb:Attributes", []))
        assert got == {"vehicleId", "timestamp", "source"}, f"Attributes condition: {cond}"

    def test_select_condition_exact(self, ui_template) -> None:
        """StringEquals (never ...IfExists) dynamodb:Select = SPECIFIC_ATTRIBUTES.
        Mutations: drop the key, or relax it to StringEqualsIfExists → fails."""
        st = _sid(_vrp_stmts(ui_template), "TelemetryLatestQuery")
        cond = _resolve(st.get("Condition", {}))
        assert cond.get("StringEquals", {}).get("dynamodb:Select") == "SPECIFIC_ATTRIBUTES", cond
        assert "StringEqualsIfExists" not in cond, cond


# ---------------------------------------------------------------------------
# CampaignsTargetQuery
# ---------------------------------------------------------------------------

class TestCampaignsTargetQuery:
    """Query on campaigns targetArn-index only — not the base table."""

    def test_exact_actions(self, ui_template) -> None:
        st = _sid(_vrp_stmts(ui_template), "CampaignsTargetQuery")
        assert _as_set(st["Action"]) == {"dynamodb:Query"}

    def test_index_only_not_base_table(self, ui_template) -> None:
        """Only targetArn-index ARN — base table must be absent.
        Mutation: widen to table/* → fails (base table now present)."""
        st = _sid(_vrp_stmts(ui_template), "CampaignsTargetQuery")
        idx_arn = _arn(f"{_CAMPAIGNS_TABLE}/index/targetArn-index")
        base_arn = _arn(_CAMPAIGNS_TABLE)
        resources = _as_set(st["Resource"])
        assert resources == {idx_arn}, f"CampaignsTargetQuery resources: {sorted(resources)}"
        assert base_arn not in resources, "base campaigns table must not be granted"


# ---------------------------------------------------------------------------
# Env vars
# ---------------------------------------------------------------------------

class TestFiEnvVarsVehicleRecord:
    """The four new env vars are present on FleetIntelligenceFunction."""

    def test_vehicle_snapshot_table_name(self, ui_template) -> None:
        assert _fi_env(ui_template).get("VEHICLE_SNAPSHOT_TABLE_NAME") == _SNAPSHOT_TABLE

    def test_live_plan_table_name(self, ui_template) -> None:
        assert _fi_env(ui_template).get("LIVE_PLAN_TABLE_NAME") == _LIVE_PLAN_TABLE

    def test_telemetry_table_name(self, ui_template) -> None:
        assert _fi_env(ui_template).get("TELEMETRY_TABLE_NAME") == _TELEMETRY_TABLE

    def test_campaigns_table_name(self, ui_template) -> None:
        assert _fi_env(ui_template).get("CAMPAIGNS_TABLE_NAME") == _CAMPAIGNS_TABLE
    def test_model_manifest_table_name(self, ui_template) -> None:
        """Platform split G3 T4: the record reads the car's model row (resolved attributes view)."""
        assert _fi_env(ui_template).get("MODEL_MANIFEST_TABLE_NAME") == _MODEL_MANIFEST_TABLE


# ---------------------------------------------------------------------------
# ModelManifestModelRowGetItem (platform split G3 T4, spec 2026-12-17-platform-core-modules Design § 10)
# ---------------------------------------------------------------------------

class TestModelManifestModelRowGetItem:
    """GetItem on the model-manifest base table, model rows only (pk MODEL#...)."""

    def test_exact_actions(self, ui_template) -> None:
        """Mutation: add Query or Scan -> fails."""
        st = _sid(_vrp_stmts(ui_template), "ModelManifestModelRowGetItem")
        assert _as_set(st["Action"]) == {"dynamodb:GetItem"}

    def test_exact_resource_base_table_only(self, ui_template) -> None:
        """Mutation: widen to table/* or add /index/* -> fails."""
        st = _sid(_vrp_stmts(ui_template), "ModelManifestModelRowGetItem")
        assert _as_set(st["Resource"]) == {_arn(_MODEL_MANIFEST_TABLE)}

    def test_leading_keys_condition_exact(self, ui_template) -> None:
        """ForAllValues:StringLike dynamodb:LeadingKeys = ["MODEL#*"], and no other condition.
        Mutations: drop the condition, or widen to ["*"] -> fails."""
        st = _sid(_vrp_stmts(ui_template), "ModelManifestModelRowGetItem")
        cond = _resolve(st.get("Condition", {}))
        assert cond == {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["MODEL#*"]}}, cond
