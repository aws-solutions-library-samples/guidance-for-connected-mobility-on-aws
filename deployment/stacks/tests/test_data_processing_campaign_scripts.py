"""Data-processing API: campaign scripts existence check (spec 2026-12-23-fwe-python-custom-functions D5/D6).

The API reads the scripts bucket only: GetObject on scripts/*, ListBucket on the bucket (so a missing key is
404), both bound to this account. Env names the bucket and its owner.

Run: deployment/.venv/bin/python -m pytest -q deployment/stacks/tests/test_data_processing_campaign_scripts.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_STAGE, _ACCOUNT, _REGION = "staging", "123456789012", "us-west-2"
_BUCKET = f"cms-{_STAGE}-campaign-scripts-{_REGION}-{_ACCOUNT}"


@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment
    from stacks.data_processing_stack import DataProcessingStack

    app = App(context={f"cms-{_STAGE}-ui-user-pool-arn": f"arn:aws:cognito-idp:{_REGION}:{_ACCOUNT}:userpool/dummy"})
    with patch.dict(os.environ, {"DEPLOYMENT_STAGE": _STAGE}):
        DataProcessingStack(app, f"cms-{_STAGE}-data-processing", env=Environment(account=_ACCOUNT, region=_REGION))
    return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-data-processing").template))


def _api_function(t: dict) -> dict:
    for res in t["Resources"].values():
        if res["Type"] == "AWS::Lambda::Function" and \
                res["Properties"].get("FunctionName") == f"cms-{_STAGE}-data-processing-api":
            return res
    raise AssertionError("API function not found")


def _statements_naming_bucket(t: dict) -> list:
    out = []
    for res in t["Resources"].values():
        if res["Type"] == "AWS::IAM::Policy":
            for st in res["Properties"]["PolicyDocument"]["Statement"]:
                if _BUCKET in json.dumps(st.get("Resource")):
                    out.append(st)
    return out


def test_env_names_bucket_and_owner(template):
    env = _api_function(template)["Properties"]["Environment"]["Variables"]
    assert env["CAMPAIGN_SCRIPTS_BUCKET"] == _BUCKET
    assert env["CAMPAIGN_SCRIPTS_BUCKET_OWNER"] == _ACCOUNT


def test_api_reads_scripts_only_in_this_account(template):
    stmts = {s["Sid"]: s for s in _statements_naming_bucket(template)}
    assert set(stmts) == {"CampaignScriptsExistenceCheck", "CampaignScriptsList"}
    get, lst = stmts["CampaignScriptsExistenceCheck"], stmts["CampaignScriptsList"]
    assert get["Action"] == "s3:GetObject" and get["Resource"] == f"arn:aws:s3:::{_BUCKET}/scripts/*"
    assert lst["Action"] == "s3:ListBucket" and lst["Resource"] == f"arn:aws:s3:::{_BUCKET}"
    for st in (get, lst):
        assert st["Effect"] == "Allow"
        assert st["Condition"] == {"StringEquals": {"s3:ResourceAccount": _ACCOUNT}}
