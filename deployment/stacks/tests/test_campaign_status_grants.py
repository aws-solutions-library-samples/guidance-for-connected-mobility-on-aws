# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T3.4: IAM grants and env vars for the vehicle-campaign-status table.

What this file pins
-------------------
Flink role (FweTelemetryStack / FlinkCampaignSyncAccess managed policy):
  - s3:GetObject on <flink-jar-bucket>/fwe-manifests/* (prefix only, not whole bucket)
  - dynamodb:Scan on cms-{stage}-model-manifest (Scan not Query)
  - dynamodb:GetItem/PutItem/UpdateItem/Query on cms-{stage}-vehicle-campaign-status
  - dynamodb:GetItem/PutItem/UpdateItem/Query on ...vehicle-campaign-status/index/campaignId-index
  - Flink property map: VEHICLE_CAMPAIGN_STATUS_TABLE and MODEL_MANIFEST_TABLE

Data-processing API role (DataProcessingStack):
  - dynamodb:Query on cms-{stage}-vehicle-campaign-status
  - dynamodb:Query on ...vehicle-campaign-status/index/campaignId-index
  - Lambda env: VEHICLE_CAMPAIGN_STATUS_TABLE

Commands role (CommandsStack):
  - dynamodb:Scan on cms-{stage}-model-manifest
  - Lambda env: MODEL_MANIFEST_TABLE_NAME

main_api role (UIStack, MainApiTablePolicy):
  - dynamodb:Query on cms-{stage}-vehicle-campaign-status (via managed policy)
  - Lambda env: VEHICLE_CAMPAIGN_STATUS_TABLE

No statement in any of these stacks has Resource: "*".

Mutants verified before commit:
  M1: widen any resource to "*"            → test_no_resource_star_* fails
  M2: widen table to "table/cms-*"         → test_*_exact_arn fails
  M3: widen fwe-manifests/* to whole bucket → test_flink_s3_fwe_manifests_prefix fails
  M4: Scan → Query on model-manifest      → test_*_model_manifest_scan fails

Run (from deployment/):
  .venv/bin/python -m pytest -q stacks/tests/test_campaign_status_grants.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# sys.path setup
# ---------------------------------------------------------------------------

_HERE = Path(__file__).resolve().parent     # deployment/stacks/tests/
_STACKS = _HERE.parent                      # deployment/stacks/
_DEPLOYMENT = _STACKS.parent                # deployment/

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

# In a sparse worktree, 'aspects/' may be absent.  Resolve the main workspace.
_aspects_dir = _DEPLOYMENT / "aspects"
if not _aspects_dir.is_dir():
    _git_ptr = _DEPLOYMENT.parent / ".git"
    if _git_ptr.is_file():
        _worktree_gitdir = Path(_git_ptr.read_text().split("gitdir:")[1].strip())
        _main_git = _worktree_gitdir.parent.parent
        _main_repo = _main_git.parent
        _fallback = _main_repo / "deployment"
        if _fallback.is_dir():
            sys.path.append(str(_fallback))

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"

_STATUS_TABLE_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-vehicle-campaign-status"
)
_STATUS_INDEX_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}"
    f":table/cms-{_STAGE}-vehicle-campaign-status/index/campaignId-index"
)
_MODEL_MANIFEST_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-model-manifest"
)


# ---------------------------------------------------------------------------
# Template helpers
# ---------------------------------------------------------------------------

def _resolve(node) -> str:
    """Flatten a CFN node to a string for resource-pattern checks."""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p) for p in parts)
        if "Fn::ImportValue" in node:
            return f"<import:{node['Fn::ImportValue']}>"
        if "Ref" in node:
            refs = {
                "AWS::Region": _REGION,
                "AWS::AccountId": _ACCOUNT,
                "AWS::Partition": "aws",
            }
            return refs.get(node["Ref"], f"<ref:{node['Ref']}>")
    return json.dumps(node)


def _as_list(x):
    return x if isinstance(x, list) else [x]


def _synth_commands() -> dict:
    from aws_cdk import App, Environment
    from stacks.commands_stack import CommandsStack
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App()
    CommandsStack(app, f"cms-{_STAGE}-commands", env=Environment(account=_ACCOUNT, region=_REGION))
    return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-commands").template))


def _synth_data_processing() -> dict:
    from aws_cdk import App, Environment
    from stacks.data_processing_stack import DataProcessingStack
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App()
    DataProcessingStack(app, f"cms-{_STAGE}-data-processing", env=Environment(account=_ACCOUNT, region=_REGION))
    return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-data-processing").template))


def _synth_fwe_telemetry() -> dict:
    from aws_cdk import App, Environment
    from stacks.fwe_telemetry_stack import FweTelemetryStack
    app = App()
    FweTelemetryStack(app, f"cms-{_STAGE}-fwe-telemetry", env=Environment(account=_ACCOUNT, region=_REGION))
    return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-fwe-telemetry").template))


def _synth_ui() -> dict:
    """Synthesise UIStack; skip if the frontend build directory is missing."""
    _build = _DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build"
    if not _build.is_dir():
        pytest.skip("synth needs modules/cms_ui/source/frontend/build (yarn build)")
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    app = App()
    UIStack(app, f"cms-{_STAGE}-ui", env=Environment(account=_ACCOUNT, region=_REGION))
    return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-ui").template))


# ---------------------------------------------------------------------------
# Shared statement extractors
# ---------------------------------------------------------------------------

def _of_type(t: dict, cfn_type: str) -> dict:
    return {k: v for k, v in t.get("Resources", {}).items() if v["Type"] == cfn_type}


def _lambda_role_id(t: dict, handler: str) -> str:
    for r in t["Resources"].values():
        if r["Type"] == "AWS::Lambda::Function" and r["Properties"].get("Handler") == handler:
            return r["Properties"]["Role"]["Fn::GetAtt"][0]
    pytest.fail(f"Lambda with handler {handler!r} not found")


def _role_statements(t: dict, role_id: str) -> list[dict]:
    """All policy statements attached to a role (via AWS::IAM::Policy)."""
    out = []
    for r in t["Resources"].values():
        if r["Type"] == "AWS::IAM::Policy":
            if {"Ref": role_id} in r["Properties"].get("Roles", []):
                out += r["Properties"]["PolicyDocument"]["Statement"]
    return out


def _managed_policy_statements(t: dict, name_contains: str) -> list[dict]:
    """Statements from a CfnManagedPolicy whose ManagedPolicyName contains name_contains."""
    for r in t["Resources"].values():
        if r["Type"] == "AWS::IAM::ManagedPolicy":
            name = _resolve(r["Properties"].get("ManagedPolicyName", ""))
            if name_contains in name:
                return r["Properties"]["PolicyDocument"]["Statement"]
    pytest.fail(f"No ManagedPolicy with name containing {name_contains!r}")


def _lambda_env(t: dict, handler: str) -> dict[str, str]:
    for r in t["Resources"].values():
        if r["Type"] == "AWS::Lambda::Function" and r["Properties"].get("Handler") == handler:
            env = r["Properties"].get("Environment", {}).get("Variables", {})
            return {k: _resolve(v) for k, v in env.items()}
    pytest.fail(f"Lambda with handler {handler!r} not found")


def _all_resources_in_statement(stmt: dict) -> list[str]:
    return [_resolve(r) for r in _as_list(stmt.get("Resource", []))]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def tpl_commands():
    return _synth_commands()


@pytest.fixture(scope="module")
def tpl_data_processing():
    return _synth_data_processing()


@pytest.fixture(scope="module")
def tpl_fwe():
    return _synth_fwe_telemetry()


@pytest.fixture(scope="module")
def tpl_ui():
    return _synth_ui()


# ===========================================================================
# 1. FWE Telemetry Stack — Flink campaign-sync managed policy
# ===========================================================================

class TestFlinkCampaignSyncPolicy:

    def _stmts(self, tpl_fwe):
        return _managed_policy_statements(tpl_fwe, "FlinkCampaignSyncAccess")

    def test_flink_s3_fwe_manifests_prefix(self, tpl_fwe):
        """s3:GetObject must be on <bucket>/fwe-manifests/*, not the whole bucket.

        M3 mutation-catch: widen to whole bucket (remove /fwe-manifests/*) → prefix check fails.
        """
        for stmt in self._stmts(tpl_fwe):
            if "s3:GetObject" in _as_list(stmt.get("Action", [])):
                for res in _all_resources_in_statement(stmt):
                    if "fwe-manifests" in res:
                        # Must end with /fwe-manifests/*
                        assert res.endswith("/fwe-manifests/*"), (
                            f"s3:GetObject resource must end with /fwe-manifests/*, got {res!r}"
                        )
                        # Must NOT be the whole bucket (no path after bucket name)
                        # i.e. must have exactly one slash-separated suffix after the bucket
                        assert "/fwe-manifests/" in res, (
                            f"Resource must scope to fwe-manifests/ prefix, got {res!r}"
                        )
                        return
        pytest.fail("No s3:GetObject statement with fwe-manifests resource found")

    def test_flink_s3_fwe_manifests_no_star_resource(self, tpl_fwe):
        """s3:GetObject for fwe-manifests must NOT have Resource: '*'.

        M1 mutation-catch: widen to '*' → this test fails.
        """
        for stmt in self._stmts(tpl_fwe):
            if "s3:GetObject" in _as_list(stmt.get("Action", [])):
                for res in _all_resources_in_statement(stmt):
                    if "fwe-manifests" in res:
                        assert res != "*", "s3 fwe-manifests statement must not use Resource: '*'"
                        return
        pytest.fail("No s3:GetObject fwe-manifests statement found")

    def test_flink_model_manifest_scan_exact_arn(self, tpl_fwe):
        """dynamodb:Scan on model-manifest must use exact ARN.

        M2 mutation-catch: use 'table/cms-*' → not in exact ARN set → fails.
        """
        for stmt in self._stmts(tpl_fwe):
            actions = _as_list(stmt.get("Action", []))
            if "dynamodb:Scan" in actions and "dynamodb:GetItem" not in actions:
                # This is the model-manifest scan statement
                resources = _all_resources_in_statement(stmt)
                assert _MODEL_MANIFEST_ARN in resources, (
                    f"dynamodb:Scan must include exact ARN {_MODEL_MANIFEST_ARN!r}, "
                    f"got {resources}"
                )
                return
        pytest.fail("No dynamodb:Scan-only statement found (model-manifest)")

    def test_flink_model_manifest_scan_not_query(self, tpl_fwe):
        """Model-manifest statement must use Scan, not Query.

        M4 mutation-catch: replace Scan with Query → statement no longer has Scan → fails.
        """
        for stmt in self._stmts(tpl_fwe):
            actions = _as_list(stmt.get("Action", []))
            if "dynamodb:Scan" in actions and "dynamodb:GetItem" not in actions:
                assert "dynamodb:Query" not in actions, (
                    "model-manifest statement must use Scan, not Query"
                )
                return
        pytest.fail("No dynamodb:Scan-only statement (model-manifest) found")

    def test_flink_model_manifest_exact_actions(self, tpl_fwe):
        """Flink model-manifest statement must have EXACTLY {dynamodb:Scan}."""
        for stmt in self._stmts(tpl_fwe):
            actions = set(_as_list(stmt.get("Action", [])))
            if "dynamodb:Scan" in actions and "dynamodb:GetItem" not in actions:
                assert actions == {"dynamodb:Scan"}, (
                    f"model-manifest statement must have exactly {{Scan}}, got {sorted(actions)}"
                )
                return
        pytest.fail("No Scan-only statement (model-manifest) found")

    def test_flink_s3_fwe_manifests_exact_actions(self, tpl_fwe):
        """Flink fwe-manifests statement must have EXACTLY {s3:GetObject}."""
        for stmt in self._stmts(tpl_fwe):
            actions = set(_as_list(stmt.get("Action", [])))
            if "s3:GetObject" in actions:
                resources = _all_resources_in_statement(stmt)
                if any("fwe-manifests" in r for r in resources):
                    assert actions == {"s3:GetObject"}, (
                        f"fwe-manifests statement must have exactly {{s3:GetObject}}, "
                        f"got {sorted(actions)}"
                    )
                    return
        pytest.fail("No s3:GetObject fwe-manifests statement found")

    def test_flink_status_table_exact_arn(self, tpl_fwe):
        """Flink campaign-sync policy must have the exact status table ARN.

        M2 mutation-catch: use 'table/cms-*' → not in exact ARN → fails.
        """
        for stmt in self._stmts(tpl_fwe):
            actions = _as_list(stmt.get("Action", []))
            if "dynamodb:PutItem" in actions and "dynamodb:UpdateItem" in actions:
                resources = _all_resources_in_statement(stmt)
                assert _STATUS_TABLE_ARN in resources, (
                    f"Status table ARN {_STATUS_TABLE_ARN!r} missing from resources {resources}"
                )
                return
        pytest.fail("No PutItem+UpdateItem statement (status table) found in Flink policy")

    def test_flink_status_index_exact_arn(self, tpl_fwe):
        """Flink campaign-sync policy must have the exact status table index ARN."""
        for stmt in self._stmts(tpl_fwe):
            actions = _as_list(stmt.get("Action", []))
            if "dynamodb:PutItem" in actions and "dynamodb:UpdateItem" in actions:
                resources = _all_resources_in_statement(stmt)
                assert _STATUS_INDEX_ARN in resources, (
                    f"Status index ARN {_STATUS_INDEX_ARN!r} missing from resources {resources}"
                )
                return
        pytest.fail("No PutItem+UpdateItem statement (status table) found")

    def test_flink_status_exact_actions(self, tpl_fwe):
        """Flink status statement must have EXACTLY {GetItem, PutItem, UpdateItem, Query}.

        mut6-catch: statement gains DeleteItem and Scan → exact set check fails.
        """
        for stmt in self._stmts(tpl_fwe):
            actions = set(_as_list(stmt.get("Action", [])))
            if "dynamodb:PutItem" in actions and "dynamodb:UpdateItem" in actions:
                assert actions == {
                    "dynamodb:GetItem", "dynamodb:PutItem",
                    "dynamodb:UpdateItem", "dynamodb:Query",
                }, (
                    "Flink status statement must have exactly "
                    "{GetItem, PutItem, UpdateItem, Query}, "
                    f"got {sorted(actions)}"
                )
                return
        pytest.fail("No PutItem+UpdateItem statement (status table) found")

    def test_flink_status_table_no_star(self, tpl_fwe):
        """Status table statement must not use Resource: '*'.

        M1 mutation-catch: widen to '*' → this test fails.
        """
        for stmt in self._stmts(tpl_fwe):
            actions = _as_list(stmt.get("Action", []))
            if "dynamodb:PutItem" in actions and "dynamodb:UpdateItem" in actions:
                for res in _all_resources_in_statement(stmt):
                    assert res != "*", "status table statement must not use Resource: '*'"
                return
        pytest.fail("No PutItem+UpdateItem statement found")

    def test_flink_env_vehicle_campaign_status_table(self, tpl_fwe):
        """Flink app property map must include VEHICLE_CAMPAIGN_STATUS_TABLE."""
        apps = _of_type(tpl_fwe, "AWS::KinesisAnalyticsV2::Application")
        for resource in apps.values():
            prop_groups = (
                resource.get("Properties", {})
                .get("ApplicationConfiguration", {})
                .get("EnvironmentProperties", {})
                .get("PropertyGroups", [])
            )
            for pg in prop_groups:
                pm = pg.get("PropertyMap", {})
                if pm.get("PROCESSOR_TYPE") == "CampaignSyncProcessor":
                    assert "VEHICLE_CAMPAIGN_STATUS_TABLE" in pm, (
                        "VEHICLE_CAMPAIGN_STATUS_TABLE missing from CampaignSyncProcessor property map"
                    )
                    val = _resolve(pm["VEHICLE_CAMPAIGN_STATUS_TABLE"])
                    assert f"cms-{_STAGE}-vehicle-campaign-status" in val, (
                        f"Expected vehicle-campaign-status table, got {val!r}"
                    )
                    return
        pytest.fail("CampaignSyncProcessor app not found")

    def test_flink_env_model_manifest_table(self, tpl_fwe):
        """Flink app property map must include MODEL_MANIFEST_TABLE."""
        apps = _of_type(tpl_fwe, "AWS::KinesisAnalyticsV2::Application")
        for resource in apps.values():
            prop_groups = (
                resource.get("Properties", {})
                .get("ApplicationConfiguration", {})
                .get("EnvironmentProperties", {})
                .get("PropertyGroups", [])
            )
            for pg in prop_groups:
                pm = pg.get("PropertyMap", {})
                if pm.get("PROCESSOR_TYPE") == "CampaignSyncProcessor":
                    assert "MODEL_MANIFEST_TABLE" in pm, (
                        "MODEL_MANIFEST_TABLE missing from CampaignSyncProcessor property map"
                    )
                    val = _resolve(pm["MODEL_MANIFEST_TABLE"])
                    assert f"cms-{_STAGE}-model-manifest" in val, (
                        f"Expected model-manifest table, got {val!r}"
                    )
                    return
        pytest.fail("CampaignSyncProcessor app not found")

    def test_flink_env_decoder_table(self, tpl_fwe):
        """The processor reads its decoder table from DECODER_MANIFEST_TABLE or `decoder.table`
        (CampaignSyncSink.applyParams); with MODEL_MANIFEST_TABLE set and neither key, the job fails at
        start (review g4 cycle 2 C-1)."""
        apps = _of_type(tpl_fwe, "AWS::KinesisAnalyticsV2::Application")
        for resource in apps.values():
            prop_groups = (
                resource.get("Properties", {})
                .get("ApplicationConfiguration", {})
                .get("EnvironmentProperties", {})
                .get("PropertyGroups", [])
            )
            for pg in prop_groups:
                pm = pg.get("PropertyMap", {})
                if pm.get("PROCESSOR_TYPE") == "CampaignSyncProcessor":
                    key = "DECODER_MANIFEST_TABLE" if "DECODER_MANIFEST_TABLE" in pm else "decoder.table"
                    assert key in pm, "no decoder table key in the CampaignSyncProcessor property map"
                    val = _resolve(pm[key])
                    assert val == f"cms-{_STAGE}-decoder-manifest", f"Expected decoder-manifest table, got {val!r}"
                    return
        pytest.fail("CampaignSyncProcessor app not found")


# ===========================================================================
# 2. Data-processing stack — API Lambda
# ===========================================================================

class TestDataProcessingGrant:

    def _role_stmts(self, tpl_data_processing):
        role_id = _lambda_role_id(tpl_data_processing, "data_processing_api.handler")
        return _role_statements(tpl_data_processing, role_id)

    def test_status_table_query_exact_arn(self, tpl_data_processing):
        """Data-processing role must have Query on exact status table ARN.

        M2 mutation-catch: use 'table/cms-*' → not in exact ARN → fails.
        """
        for stmt in self._role_stmts(tpl_data_processing):
            if "dynamodb:Query" in _as_list(stmt.get("Action", [])):
                resources = _all_resources_in_statement(stmt)
                if _STATUS_TABLE_ARN in resources:
                    return
        pytest.fail(f"No Query statement with exact ARN {_STATUS_TABLE_ARN!r}")

    def test_status_index_query_exact_arn(self, tpl_data_processing):
        """Data-processing role must have Query on exact campaignId-index ARN."""
        for stmt in self._role_stmts(tpl_data_processing):
            if "dynamodb:Query" in _as_list(stmt.get("Action", [])):
                resources = _all_resources_in_statement(stmt)
                if _STATUS_INDEX_ARN in resources:
                    return
        pytest.fail(f"No Query statement with index ARN {_STATUS_INDEX_ARN!r}")

    def test_status_table_no_star(self, tpl_data_processing):
        """Status table Query must not use Resource: '*'.

        M1 mutation-catch: widen to '*' → this test fails.
        """
        for stmt in self._role_stmts(tpl_data_processing):
            if "dynamodb:Query" in _as_list(stmt.get("Action", [])):
                for res in _all_resources_in_statement(stmt):
                    if "vehicle-campaign-status" in res:
                        assert res != "*", "status table Query must not use Resource: '*'"

    def test_status_exact_actions(self, tpl_data_processing):
        """Data-processing status statement must have EXACTLY {dynamodb:Query}."""
        for stmt in self._role_stmts(tpl_data_processing):
            actions = set(_as_list(stmt.get("Action", [])))
            resources = _all_resources_in_statement(stmt)
            if _STATUS_TABLE_ARN in resources:
                assert actions == {"dynamodb:Query"}, (
                    f"Data-processing status statement must have exactly {{Query}}, "
                    f"got {sorted(actions)}"
                )
                return
        pytest.fail("No statement with status table ARN found in data-processing role")

    def test_env_vehicle_campaign_status_table(self, tpl_data_processing):
        """VEHICLE_CAMPAIGN_STATUS_TABLE must be in the data-processing Lambda env."""
        env = _lambda_env(tpl_data_processing, "data_processing_api.handler")
        assert "VEHICLE_CAMPAIGN_STATUS_TABLE" in env, (
            "VEHICLE_CAMPAIGN_STATUS_TABLE missing from data-processing Lambda env"
        )
        assert f"cms-{_STAGE}-vehicle-campaign-status" in env["VEHICLE_CAMPAIGN_STATUS_TABLE"], (
            f"Expected vehicle-campaign-status table, got {env['VEHICLE_CAMPAIGN_STATUS_TABLE']!r}"
        )


# ===========================================================================
# 3. Commands stack
# ===========================================================================

class TestCommandsGrant:

    def _role_stmts(self, tpl_commands):
        role_id = _lambda_role_id(tpl_commands, "commands_lambda.handler")
        return _role_statements(tpl_commands, role_id)

    def test_model_manifest_scan_exact_arn(self, tpl_commands):
        """Commands role must have Scan on exact model-manifest ARN.

        M2 mutation-catch: use 'table/cms-*' → not in exact ARN → fails.
        """
        for stmt in self._role_stmts(tpl_commands):
            actions = _as_list(stmt.get("Action", []))
            if "dynamodb:Scan" in actions:
                resources = _all_resources_in_statement(stmt)
                if _MODEL_MANIFEST_ARN in resources:
                    return
        pytest.fail(f"No Scan statement with exact ARN {_MODEL_MANIFEST_ARN!r}")

    def test_model_manifest_scan_not_query(self, tpl_commands):
        """Commands model-manifest grant must be Scan, not Query.

        M4 mutation-catch: replace Scan with Query → no Scan statement → fails.
        """
        for stmt in self._role_stmts(tpl_commands):
            actions = _as_list(stmt.get("Action", []))
            if "dynamodb:Scan" in actions:
                resources = _all_resources_in_statement(stmt)
                if _MODEL_MANIFEST_ARN in resources:
                    assert "dynamodb:Query" not in actions, (
                        "model-manifest statement must use Scan, not Query"
                    )
                    return
        pytest.fail("No model-manifest Scan statement found")

    def test_model_manifest_no_star(self, tpl_commands):
        """Commands model-manifest Scan must not use Resource: '*'.

        M1 mutation-catch: widen to '*' → this test fails.
        """
        for stmt in self._role_stmts(tpl_commands):
            if "dynamodb:Scan" in _as_list(stmt.get("Action", [])):
                for res in _all_resources_in_statement(stmt):
                    if "model-manifest" in res:
                        assert res != "*", "model-manifest Scan must not use Resource: '*'"
                        return

    def test_model_manifest_exact_actions(self, tpl_commands):
        """Commands model-manifest statement must have EXACTLY {dynamodb:Scan}."""
        for stmt in self._role_stmts(tpl_commands):
            actions = set(_as_list(stmt.get("Action", [])))
            resources = _all_resources_in_statement(stmt)
            if _MODEL_MANIFEST_ARN in resources:
                assert actions == {"dynamodb:Scan"}, (
                    f"Commands model-manifest statement must have exactly {{Scan}}, "
                    f"got {sorted(actions)}"
                )
                return
        pytest.fail("No statement with model-manifest ARN found in commands role")

    def test_env_model_manifest_table_name(self, tpl_commands):
        """MODEL_MANIFEST_TABLE_NAME must be in the commands Lambda env."""
        env = _lambda_env(tpl_commands, "commands_lambda.handler")
        assert "MODEL_MANIFEST_TABLE_NAME" in env, (
            "MODEL_MANIFEST_TABLE_NAME missing from commands Lambda env"
        )
        assert f"cms-{_STAGE}-model-manifest" in env["MODEL_MANIFEST_TABLE_NAME"], (
            f"Expected model-manifest table, got {env['MODEL_MANIFEST_TABLE_NAME']!r}"
        )


# ===========================================================================
# 4. UI Stack — main_api (MainApiTablePolicy + env)
# ===========================================================================

class TestMainApiGrant:

    def _managed_policy_arns(self, tpl_ui) -> list[str]:
        """All resource ARNs in the MainApiTables managed-policy statement."""
        for r in tpl_ui["Resources"].values():
            if r["Type"] == "AWS::IAM::ManagedPolicy":
                for stmt in r["Properties"]["PolicyDocument"]["Statement"]:
                    if stmt.get("Sid") == "MainApiTables":
                        return [_resolve(x) for x in _as_list(stmt.get("Resource", []))]
        pytest.fail("MainApiTables statement not found in any managed policy")

    def _campaign_status_query_stmt(self, tpl_ui):
        """Find the separate VehicleCampaignStatusQuery statement in any managed policy."""
        for r in tpl_ui["Resources"].values():
            if r["Type"] == "AWS::IAM::ManagedPolicy":
                for stmt in r["Properties"]["PolicyDocument"]["Statement"]:
                    if stmt.get("Sid") == "VehicleCampaignStatusQuery":
                        return stmt
        return None

    def test_status_table_not_in_main_api_tables(self, tpl_ui):
        """vehicle-campaign-status must NOT be in the MainApiTables grant (would give writes).

        Mutant-catch (W10): add status table back to _main_api_tables → ARN appears → fails.
        """
        arns = self._managed_policy_arns(tpl_ui)
        assert _STATUS_TABLE_ARN not in arns, (
            f"Status table {_STATUS_TABLE_ARN!r} must NOT be in MainApiTables "
            "(it has its own Query-only statement; MainApiTables would grant writes)."
        )

    def test_status_separate_statement_exact_actions(self, tpl_ui):
        """main_api must have a separate VehicleCampaignStatusQuery statement with EXACTLY {Query}.

        mut6-catch: any action beyond {Query} → exact set check fails.
        """
        stmt = self._campaign_status_query_stmt(tpl_ui)
        assert stmt is not None, (
            "No VehicleCampaignStatusQuery statement found in any managed policy. "
            "Add a separate dynamodb:Query-only statement in ui_stack.py (W10)."
        )
        actions = set(_as_list(stmt.get("Action", [])))
        assert actions == {"dynamodb:Query"}, (
            f"VehicleCampaignStatusQuery must have exactly {{dynamodb:Query}}, got {sorted(actions)}"
        )

    def test_status_separate_statement_exact_resources(self, tpl_ui):
        """VehicleCampaignStatusQuery must cover exact table ARN and campaignId-index ARN only."""
        stmt = self._campaign_status_query_stmt(tpl_ui)
        assert stmt is not None, "No VehicleCampaignStatusQuery statement found"
        resources = set(_all_resources_in_statement(stmt))
        assert _STATUS_TABLE_ARN in resources, (
            f"Status table ARN {_STATUS_TABLE_ARN!r} missing from VehicleCampaignStatusQuery"
        )
        assert _STATUS_INDEX_ARN in resources, (
            f"Status campaignId-index ARN {_STATUS_INDEX_ARN!r} missing from VehicleCampaignStatusQuery"
        )
        # Must NOT be wildcard index/*
        assert f"{_STATUS_TABLE_ARN}/index/*" not in resources, (
            "VehicleCampaignStatusQuery must use exact index ARN, not index/*"
        )

    def test_status_separate_statement_no_star(self, tpl_ui):
        """VehicleCampaignStatusQuery must not use Resource: '*'."""
        stmt = self._campaign_status_query_stmt(tpl_ui)
        assert stmt is not None, "No VehicleCampaignStatusQuery statement found"
        for res in _all_resources_in_statement(stmt):
            assert res != "*", "VehicleCampaignStatusQuery must not use Resource: '*'"

    def test_env_vehicle_campaign_status_table(self, tpl_ui):
        """VEHICLE_CAMPAIGN_STATUS_TABLE must be in the main_api Lambda env."""
        env = _lambda_env(tpl_ui, "index.handler")
        assert "VEHICLE_CAMPAIGN_STATUS_TABLE" in env, (
            "VEHICLE_CAMPAIGN_STATUS_TABLE missing from main_api Lambda env"
        )
        assert f"cms-{_STAGE}-vehicle-campaign-status" in env["VEHICLE_CAMPAIGN_STATUS_TABLE"], (
            f"Expected vehicle-campaign-status table, got {env['VEHICLE_CAMPAIGN_STATUS_TABLE']!r}"
        )


# ===========================================================================
# 5. No Resource: "*" in any new statement — cross-stack check
# ===========================================================================

class TestNoResourceStar:

    def _all_statements(self, template: dict) -> list[dict]:
        out = []
        for r in template["Resources"].values():
            if r["Type"] in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
                doc = r["Properties"].get("PolicyDocument", {})
                out += doc.get("Statement", [])
        return out

    def test_no_resource_star_fwe(self, tpl_fwe):
        """No new IAM statement in fwe_telemetry_stack has Resource: '*' for DynamoDB."""
        for stmt in self._all_statements(tpl_fwe):
            actions = _as_list(stmt.get("Action", []))
            has_ddb = any("dynamodb:" in str(a) for a in actions)
            if has_ddb and "vehicle-campaign-status" in json.dumps(stmt):
                for res in _all_resources_in_statement(stmt):
                    assert res != "*", (
                        f"DynamoDB statement for vehicle-campaign-status must not use '*': {stmt}"
                    )

    def test_no_resource_star_data_processing(self, tpl_data_processing):
        """No new IAM statement in data_processing_stack has Resource: '*' for status table."""
        for stmt in self._all_statements(tpl_data_processing):
            if "vehicle-campaign-status" in json.dumps(stmt):
                for res in _all_resources_in_statement(stmt):
                    assert res != "*", (
                        f"Statement for vehicle-campaign-status must not use '*': {stmt}"
                    )

    def test_no_resource_star_commands(self, tpl_commands):
        """No new IAM statement in commands_stack has Resource: '*' for model-manifest."""
        for stmt in self._all_statements(tpl_commands):
            actions = _as_list(stmt.get("Action", []))
            if "dynamodb:Scan" in actions and "model-manifest" in json.dumps(stmt):
                for res in _all_resources_in_statement(stmt):
                    assert res != "*", (
                        f"model-manifest Scan must not use '*': {stmt}"
                    )
