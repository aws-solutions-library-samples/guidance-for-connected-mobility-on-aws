# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The recall campaign index key has one writer (security review p223 cycle 1 W1).

The results bucket policy denies ``s3:PutObject`` and ``s3:DeleteObject`` on exactly
``fleet-intelligence/_cache/fi-recall-campaign-index-v1/index.json`` to every principal whose ARN is not the FI
Lambda role in ``cms-{stage}-ui``. The literals below are restated on purpose rather than imported from
``_fleet_intelligence_naming``, so a change there fails here instead of moving both sides together.
The UI-side half (the synthesized role's name matches the pattern, no other UI role does) is in
``test_ui_stack_fi_recall.py``.

Mutations this file catches:
  M-W1a  resource widened to the cache prefix (or `fleet-intelligence/*`) -> test_statement_is_exact
  M-W1b  condition dropped                                                 -> test_statement_is_exact
  M-W1c  pattern widened to `cms-staging-ui-*` (matches every UI role)      -> test_statement_is_exact,
                                                                              test_pattern_matches_only_the_fi_role
  M-W1d  Effect Allow / action removed                                      -> test_statement_is_exact
  M-W1e  consumer Regions' index keys dropped from the Deny                  -> test_statement_is_exact
  M-G1..4 owner-Region guard (spec 2026-12-15-us-east-1-stage-owner D5)       -> test_owner_region_guard_is_exact
"""
from __future__ import annotations

import fnmatch
import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_STACK = f"cms-{_STAGE}-ui-analytics"
_SID = "RecallCampaignIndexWriterIsFiRole"
_INDEX_KEY = "fleet-intelligence/_cache/fi-recall-campaign-index-v1/index.json"
_WRITER_PATTERN = "cms-staging-ui-FleetIntelligenceRole18594AC3-*"
# Spec 2026-12-15-us-east-1-stage-owner D5: every consumer Region's index key, and the owner-Region guard.
_CONSUMER_INDEX_KEYS = "fleet-intelligence/regions/*/_cache/fi-recall-campaign-index-v1/index.json"
_GUARD_SID = "StageRootFiCachesWrittenFromOwnerRegion"
_OWNER = "us-west-2"


@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment

    from stacks.fleet_intelligence_analytics_stack import FleetIntelligenceAnalyticsStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App(context={})
    FleetIntelligenceAnalyticsStack(app, _STACK, stage=_STAGE, owner_region="us-west-2",
                                    env=Environment(account=_ACCOUNT, region="us-west-2"))
    return json.loads(json.dumps(app.synth().get_stack_by_name(_STACK).template))


def _bucket_logical_id(template: dict) -> str:
    ids = [k for k, v in template["Resources"].items() if v["Type"] == "AWS::S3::Bucket"]
    assert len(ids) == 1, ids
    return ids[0]


def _policy_statements(template: dict) -> list[dict]:
    pols = [v for v in template["Resources"].values() if v["Type"] == "AWS::S3::BucketPolicy"]
    assert len(pols) == 1, f"expected one bucket policy, got {len(pols)}"
    assert pols[0]["Properties"]["Bucket"] == {"Ref": _bucket_logical_id(template)}
    return pols[0]["Properties"]["PolicyDocument"]["Statement"]


def test_statement_is_exact(template):
    stmts = [s for s in _policy_statements(template) if s.get("Sid") == _SID]
    assert len(stmts) == 1, f"expected one {_SID} statement, got {len(stmts)}"
    bucket = _bucket_logical_id(template)
    assert stmts[0] == {
        "Sid": _SID,
        "Effect": "Deny",
        "Principal": {"AWS": "*"},
        "Action": ["s3:PutObject", "s3:DeleteObject"],
        "Resource": [
            {"Fn::Join": ["", [{"Fn::GetAtt": [bucket, "Arn"]}, f"/{_INDEX_KEY}"]]},
            {"Fn::Join": ["", [{"Fn::GetAtt": [bucket, "Arn"]}, f"/{_CONSUMER_INDEX_KEYS}"]]},
        ],
        "Condition": {"ArnNotLike": {"aws:PrincipalArn": {"Fn::Join": ["", [
            "arn:", {"Ref": "AWS::Partition"}, f":iam::{_ACCOUNT}:role/{_WRITER_PATTERN}"]]}}},
    }


def test_no_other_statement_touches_the_index_key(template):
    """The other statements are enforce_ssl's SecureTransport deny and the owner-Region guard (a Deny); nothing
    grants the key."""
    others = [s for s in _policy_statements(template) if s.get("Sid") not in (_SID, _GUARD_SID)]
    assert len(others) == 1 and others[0]["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}, others
    assert all(s["Effect"] == "Deny" for s in _policy_statements(template))


def test_owner_region_guard_is_exact(template):
    """Lambda code outside the owner Region may not write or delete the stage-root FI caches (spec D5). Mutations:
    M-G1 region widened to `*` or the deploying Region dropped, M-G2 `Null` dropped (the Deny would then also hit
    operators and every non-Lambda caller), M-G3 resource widened past `_cache/`, M-G4 Allow."""
    stmts = [s for s in _policy_statements(template) if s.get("Sid") == _GUARD_SID]
    assert len(stmts) == 1, stmts
    bucket = _bucket_logical_id(template)
    assert stmts[0] == {
        "Sid": _GUARD_SID,
        "Effect": "Deny",
        "Principal": {"AWS": "*"},
        "Action": ["s3:PutObject", "s3:DeleteObject"],
        "Resource": {"Fn::Join": ["", [{"Fn::GetAtt": [bucket, "Arn"]}, "/fleet-intelligence/_cache/*"]]},
        "Condition": {
            "Null": {"lambda:SourceFunctionArn": "false"},
            "ArnNotLike": {"lambda:SourceFunctionArn": {"Fn::Join": ["", [
                "arn:", {"Ref": "AWS::Partition"}, f":lambda:{_OWNER}:{_ACCOUNT}:function:*"]]}},
        },
    }


def test_owner_region_is_required():
    from aws_cdk import App, Environment

    from stacks.fleet_intelligence_analytics_stack import FleetIntelligenceAnalyticsStack  # noqa: PLC0415

    with pytest.raises(TypeError):
        FleetIntelligenceAnalyticsStack(App(), "x", stage=_STAGE, env=Environment(account=_ACCOUNT, region=_OWNER))
    with pytest.raises(ValueError):
        FleetIntelligenceAnalyticsStack(App(), "y", stage=_STAGE, owner_region="*",
                                        env=Environment(account=_ACCOUNT, region=_OWNER))


def test_pattern_is_the_naming_module_value():
    from stacks import _fleet_intelligence_naming as fi_naming  # noqa: PLC0415

    assert fi_naming.RECALL_CAMPAIGN_INDEX_KEY == _INDEX_KEY
    assert fi_naming.CONSUMER_RECALL_CAMPAIGN_INDEX_KEY_PATTERN == _CONSUMER_INDEX_KEYS
    assert fnmatch.fnmatchcase(fi_naming.recall_campaign_index_key("us-west-2", "ap-northeast-1"),
                               _CONSUMER_INDEX_KEYS)
    assert fi_naming.recall_index_writer_role_name_pattern(_STAGE) == _WRITER_PATTERN


@pytest.mark.parametrize("name,matches", [
    ("cms-staging-ui-FleetIntelligenceRole18594AC3-2bC21ilVPEkD", True),    # the live role (2026-12-12)
    ("cms-staging-ui-ManagedHistoryTopupRoleABCD1234-xyz", False),
    ("cms-staging-ui-VehicleSnapshotRole0011AABB-xyz", False),
    ("cms-staging-ui-analytics-WarmerRole12345678-xyz", False),
    ("cms-staging-simulation-LiveTierPlannerRole1234ABCD-xyz", False),
    ("cms-prod-ui-FleetIntelligenceRole18594AC3-2bC21ilVPEkD", False),     # another stage's role
    ("cms-staging-ui-FleetIntelligenceRole18594AC3", False),               # no suffix: not a CFN name
])
def test_pattern_matches_only_the_fi_role(name, matches):
    """ArnNotLike uses `*`/`?` wildcards like fnmatchcase on these names (no `[` in any of them)."""
    from stacks import _fleet_intelligence_naming as fi_naming  # noqa: PLC0415

    assert fnmatch.fnmatchcase(name, fi_naming.recall_index_writer_role_name_pattern(_STAGE)) is matches
