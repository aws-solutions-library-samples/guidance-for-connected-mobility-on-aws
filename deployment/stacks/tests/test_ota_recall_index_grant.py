# SPDX-License-Identifier: Apache-2.0
"""OTA API read of the FI recall campaign index (SDV OTA D-223a/b): one GetObject on one key, env, lockstep.

Mutation this file catches (prompt 223):
  M-IAM-1  widen the grant to the bucket (``<bucket>/*``) or a prefix -> test_api_role_reads_only_the_index_key

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_recall_index_grant.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_DEPLOYMENT.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks import _fleet_intelligence_naming as fi_naming  # noqa: E402
from stacks import ota_stack as ota  # noqa: E402
from test_ota_policy_helpers import role_statements  # noqa: E402

_ACCOUNT = "123456789012"  # AWS documentation placeholder
_INDEX_KEY = "fleet-intelligence/_cache/fi-recall-campaign-index-v1/index.json"
_BUCKET = f"cms-staging-athena-results-{_ACCOUNT}-us-east-1"


@pytest.fixture(scope="module")
def tpl() -> dict:
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template

    stack = ota.OtaStack(App(), ota.stack_name("staging"), stage="staging",
                         env=Environment(account=_ACCOUNT, region="us-west-2"))
    return Template.from_stack(stack).to_json()


def _list(v) -> list:
    return v if isinstance(v, list) else [v]


def _s3_statements(tpl: dict) -> list[dict]:
    stmts = role_statements({ota.stack_name("staging"): tpl})[ota.api_role_name("staging", "us-west-2")]
    return [st for st in stmts if st["Effect"] == "Allow"
            and any(str(a).startswith("s3:") or a == "*" for a in _list(st["Action"]))]


def test_api_role_reads_only_the_index_key(tpl):
    """M-IAM-1: exactly one statement reaches the FI results bucket: GetObject on the index key, no wildcard."""
    on_results = [st for st in _s3_statements(tpl) if any(
        r == "*" or _BUCKET in r or "athena-results" in r for r in _list(st["Resource"]))]
    assert len(on_results) == 1, f"API role statements reaching the FI results bucket: {on_results}"
    (st,) = on_results
    assert _list(st["Action"]) == ["s3:GetObject"], st
    assert _list(st["Resource"]) == [f"arn:*:s3:::{_BUCKET}/{_INDEX_KEY}"], st
    assert not st.get("Condition")


def test_api_role_s3_statements_are_the_artifact_grant_and_the_index_grant(tpl):
    """No other S3 statement on the API role (the artifact/assignments grant predates D-223; ListBucket on the
    artifact bucket is SDV T8.5's, pinned in test_ota_stack_resources.py)."""
    stmts = _s3_statements(tpl)
    assert len(stmts) == 3, stmts
    other = [st for st in stmts if _BUCKET not in str(st["Resource"])]
    listing = [st for st in other if _list(st["Action"]) == ["s3:ListBucket"]]
    assert len(listing) == 1, other
    (art,) = [st for st in other if st is not listing[0]]
    assert sorted(_list(art["Action"])) == ["s3:GetObject", "s3:PutObject"]
    bucket = ota.artifact_bucket_name("staging", "us-west-2", _ACCOUNT)
    assert sorted(_list(art["Resource"])) == [f"arn:*:s3:::{bucket}/ota/artifacts/*",
                                              f"arn:*:s3:::{bucket}/ota/assignments/*"]


def test_api_lambda_env_names_the_index(tpl):
    fns = [v for v in tpl["Resources"].values() if v["Type"] == "AWS::Lambda::Function"
           and v["Properties"].get("FunctionName") == ota.api_function_name("staging")]
    (fn,) = fns
    env = fn["Properties"]["Environment"]["Variables"]
    assert env["OTA_RECALL_INDEX_BUCKET"] == _BUCKET == fi_naming.results_bucket_name("staging", _ACCOUNT)
    assert env["OTA_RECALL_INDEX_KEY"] == _INDEX_KEY == fi_naming.RECALL_CAMPAIGN_INDEX_KEY
    assert env["OTA_RECALL_INDEX_REGION"] == "us-east-1" == fi_naming.ADP_REGION


def test_writer_key_equals_the_granted_key(monkeypatch):
    """The FI writer derives the key from ATHENA_OUTPUT_LOC; it must be the key the OTA role may read."""
    from services.fleet_intelligence import lifecycle_cache

    monkeypatch.setenv("ATHENA_OUTPUT_LOC", fi_naming.results_output_location("staging", _ACCOUNT))
    assert lifecycle_cache.recall_campaign_index_location() == (
        fi_naming.results_bucket_name("staging", _ACCOUNT), fi_naming.RECALL_CAMPAIGN_INDEX_KEY)


def test_fi_role_can_write_the_index_key():
    """The FI Lambda role's results-bucket grant (ui_stack AthenaResultsBucketAccess) covers the index key."""
    src = (_DEPLOYMENT / "stacks" / "ui_stack.py").read_text()
    block = src.split('sid="AthenaResultsBucketAccess"', 1)[1].split("))", 1)[0]
    assert '"s3:PutObject"' in block and 'f"arn:aws:s3:::{fi_results_bucket}/*"' in block
