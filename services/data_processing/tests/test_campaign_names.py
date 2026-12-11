# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""POST /campaigns refuses a campaign name the telemetry pipeline would drop.

Issue ``2026-11-08-flink-unknown-campaign-drops-silent``. A campaign's ``campaignName`` is its
frames' FleetWise ``campaignSyncId``, and Flink ``TelemetryDataProcessor`` stores frames only for
the names in ``TELEMETRY_TABLE_CAMPAIGN_PREFIXES``; the live tier's campaign lost 10 days of rows
under an unlisted name (issue ``2026-11-07-live-tier-fwe-telemetry-rows-dropped``).

``campaign_names`` copies both Java lists; the parity tests read the Java source, so they need no
JVM, and CI's ``drift-guards`` job runs this file.
"""
from __future__ import annotations

import json
import os
import re
import sys
from unittest.mock import MagicMock, patch

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_LAMBDA = os.path.join(os.path.dirname(_HERE), "lambda")
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_JAVA = os.path.join(
    _REPO, "modules", "flink", "src", "main", "java", "com", "cms", "telemetry",
    "TelemetryDataProcessor.java",
)
_VECTORS_PATH = os.path.join(
    _REPO, "modules", "flink", "src", "test", "resources",
    "campaign_validation_vectors.json",
)
if _LAMBDA not in sys.path:
    sys.path.insert(0, _LAMBDA)

with open(_VECTORS_PATH, encoding="utf-8") as _vf:
    _VEC = json.load(_vf)

import campaign_names  # noqa: E402


def _java_list(name: str) -> list[str]:
    src = open(_JAVA, encoding="utf-8").read()
    m = re.search(rf"\b{name}\s*=\s*List\.of\((?P<body>[^;]*?)\)\s*;", src, re.S)
    assert m, f"{name} = List.of(...) not found in TelemetryDataProcessor.java"
    body = re.sub(r"//[^\n]*", "", m.group("body"))
    values = re.findall(r'"([^"\\]*)"', body)
    assert values, f"no string literals in {name}"
    return values


# ---- parity with the Flink filter -------------------------------------------------------

def test_kept_prefixes_match_the_flink_list():
    assert list(campaign_names.TELEMETRY_TABLE_CAMPAIGN_PREFIXES) == _java_list(
        "TELEMETRY_TABLE_CAMPAIGN_PREFIXES")


def test_routed_prefixes_match_the_flink_list():
    assert list(campaign_names.ROUTED_CAMPAIGN_PREFIXES) == _java_list("ROUTED_CAMPAIGN_PREFIXES")


def test_the_safety_prefix_is_a_routed_prefix():
    assert campaign_names.SAFETY_CAMPAIGN_PREFIX in campaign_names.ROUTED_CAMPAIGN_PREFIXES


def test_expected_lists_exactly():
    """Hard-coded, so a change to both copies together still needs this file to change."""
    assert campaign_names.TELEMETRY_TABLE_CAMPAIGN_PREFIXES == (
        "cms-fleet-telemetry", "cms-fleet-gps", "cms-live-vehicle-signals")
    assert campaign_names.ROUTED_CAMPAIGN_PREFIXES == ("cms-safety-", "uds-dtc-")


# ---- the rule ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "cms-fleet-telemetry-30s", "cms-fleet-telemetry-60s", "cms-fleet-gps-10s",
    "cms-live-vehicle-signals", "cms-fleet-gps-my-trucks",
])
@pytest.mark.parametrize("has_event_ref", [False, True])
def test_telemetry_table_names_are_accepted(name, has_event_ref):
    assert campaign_names.create_name_error(name, has_event_ref) is None


def test_a_safety_name_is_accepted_only_with_an_event_ref():
    assert campaign_names.create_name_error("cms-safety-harsh-braking", True) is None
    err = campaign_names.create_name_error("cms-safety-harsh-braking", False)
    assert err and "cms-fleet-telemetry" in err


@pytest.mark.parametrize("name", [
    "customer-campaign-1", "harsh-test", "copy-of-cms-live-vehicle-signals", "CMS-FLEET-GPS-10S",
    "uds-dtc-polling", "uds-dtc-MRDN00000000-4306b2d2", "cms-safety", " cms-fleet-gps-10s", "",
])
@pytest.mark.parametrize("has_event_ref", [False, True])
def test_names_the_pipeline_would_drop_are_refused(name, has_event_ref):
    err = campaign_names.create_name_error(name, has_event_ref)
    assert err, name
    assert all(p in err for p in campaign_names.TELEMETRY_TABLE_CAMPAIGN_PREFIXES), err
    assert ("cms-safety-" in err) is has_event_ref, err


@pytest.mark.parametrize("name", [7, ["cms-fleet-gps-10s"], {"n": 1}])
def test_a_non_string_name_is_refused(name):
    assert campaign_names.create_name_error(name, False) == "campaignName must be a string"


@pytest.mark.parametrize("name,has_event_ref", [
    ("cms-fleet-gps@v2", False),
    ("cms-fleet-telemetry@hash12", True),
    ("cms-safety-harsh@test", True),
])
def test_at_sign_in_name_is_refused(name, has_event_ref):
    """'@' is the sync-ID separator and may not appear in a campaign name (D3)."""
    err = campaign_names.create_name_error(name, has_event_ref)
    assert err is not None, f"Expected refusal for {name!r}"
    assert "@" in err, f"Expected '@' in error message, got: {err!r}"


# ---- POST /campaigns ------------------------------------------------------------------

with patch.dict(os.environ, {
    "AWS_DEFAULT_REGION": os.environ.get("AWS_DEFAULT_REGION", "us-west-2"),
    "SIGNAL_CATALOG_TABLE": "test-signal-catalog",
    "DATA_SOURCE_CONFIGS_TABLE": "test-data-sources",
    "MANIFESTS_BUCKET": "test-manifests",
    "CAMPAIGNS_TABLE": "test-campaigns",
    "DEPLOYMENT_STAGE": "test",
}):
    import data_processing_api as api  # noqa: E402

from tests.manifest_fakes import fake_manifest_tables  # noqa: E402


def _post(body, groups="connected-services"):
    return {
        "httpMethod": "POST",
        "path": "/campaigns",
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"claims": {"cognito:groups": groups, "sub": "test-sub"}}},
    }


@pytest.fixture
def table():
    t = MagicMock()
    t.meta.client.exceptions.ConditionalCheckFailedException = type("CCF", (Exception,), {})
    # T3.3: also mock signal_catalog_table, decoder_table, and model_manifest_table so
    # create_campaign validation passes when the body includes valid signals.
    cat = MagicMock()
    cat.scan.return_value = {'Items': [{'signal_id': 1}]}
    ctx_tables = fake_manifest_tables({'cms-fleet-v3': [1]})
    with patch.object(api, "campaigns_table", t), \
         patch.object(api, "signal_catalog_table", cat), \
         patch.object(api, "decoder_table", ctx_tables.decoder), \
         patch.object(api, "model_manifest_table", ctx_tables.models):
        yield t


@pytest.mark.parametrize("groups", ["connected-services", "platform-admin"])
@pytest.mark.parametrize("body", [
    {"campaignName": "customer-campaign-1"},
    {"campaignName": "harsh-test", "eventRef": "harsh_braking",
     "collectionScheme": {"type": "CONDITION_BASED", "conditionExpression": "x"}},
    {"campaignName": "cms-safety-harsh-test"},
    {"campaignName": "cms-safety-harsh-test", "eventRef": ""},
    {"campaignName": "cms-safety-harsh-test", "eventRef": None},
    {"campaignName": "uds-dtc-polling"},
    {"name": "my-campaign"},
    {"campaignName": 7},
])
def test_handler_refuses_a_dropped_name_with_400_and_writes_nothing(table, groups, body):
    resp = api.handler(_post(body, groups), None)
    assert resp["statusCode"] == 400, resp
    err = json.loads(resp["body"])["error"]
    assert err.startswith("campaignName must"), err
    table.put_item.assert_not_called()


@pytest.mark.parametrize("body", [
    {"campaignName": "cms-fleet-telemetry-15s", "decoderManifestId": "cms-fleet-v3",
     "collectionScheme": {"type": "TIME_BASED", "periodMs": 60000}, "signalsToCollect": [1]},
    {"name": "cms-fleet-gps-5s", "decoderManifestId": "cms-fleet-v3",
     "collectionScheme": {"type": "TIME_BASED", "periodMs": 60000}, "signalsToCollect": [1]},
    {"campaignName": "cms-live-vehicle-signals-v2", "decoderManifestId": "cms-fleet-v3",
     "collectionScheme": {"type": "TIME_BASED", "periodMs": 60000}, "signalsToCollect": [1]},
    {"campaignName": "cms-safety-harsh-test", "eventRef": "harsh_braking",
     "decoderManifestId": "cms-fleet-v3",
     "collectionScheme": {"type": "CONDITION_BASED", "conditionExpression": "signal(1) > 0"},
     "signalsToCollect": [1]},
])
def test_handler_creates_a_kept_name(table, body):
    resp = api.handler(_post(body), None)
    assert resp["statusCode"] == 201, resp
    table.put_item.assert_called_once()
    item = table.put_item.call_args.kwargs["Item"]
    assert item["campaignName"] == (body.get("campaignName") or body.get("name"))
    assert item["targetArn"] == "template"


def test_the_name_rule_runs_before_owner_derivation(table):
    """A fleet operator with two fleets gets the name error for a bad name (nothing to own yet)
    and the owner error for a good one: the rule is not hidden behind another 400."""
    ev = _post({"campaignName": "customer-campaign-1"}, groups="fleet-operator")
    ev["requestContext"]["authorizer"]["claims"]["custom:fleetIds"] = "fleet-a,fleet-b"
    resp = api.handler(ev, None)
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["error"].startswith("campaignName must")
    ev = _post({"campaignName": "cms-fleet-gps-10s-a"}, groups="fleet-operator")
    ev["requestContext"]["authorizer"]["claims"]["custom:fleetIds"] = "fleet-a,fleet-b"
    resp = api.handler(ev, None)
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["error"].startswith("owner derivation failed")
    table.put_item.assert_not_called()


def test_a_viewer_still_gets_403_before_the_name_rule(table):
    resp = api.handler(_post({"campaignName": "customer-campaign-1"}, groups="fleet-viewer"), None)
    assert resp["statusCode"] == 403
    table.put_item.assert_not_called()


# ===========================================================================
# names vectors from the shared contract
# ===========================================================================

@pytest.mark.parametrize(
    "case",
    _VEC["names"],
    ids=[n["name"] for n in _VEC["names"]],
)
def test_names_from_vectors(case):
    """Every entry in the shared 'names' vector must pass through create_name_error correctly."""
    err = campaign_names.create_name_error(case["name"], False)
    if case["ok"]:
        assert err is None, f"name {case['name']!r}: expected ok, got {err!r}"
    else:
        assert err is not None, (
            f"name {case['name']!r}: expected refusal (code={case['code']}), got None"
        )
        if case["code"] == "NAME_HAS_AT":
            assert "@" in err, (
                f"name {case['name']!r}: expected '@' in error message, got {err!r}"
            )
        if case["code"] == "NAME_TOO_LONG":
            assert str(campaign_names.MAX_NAME_LENGTH) in err, (
                f"name {case['name']!r}: expected the length cap in the error message, got {err!r}"
            )
