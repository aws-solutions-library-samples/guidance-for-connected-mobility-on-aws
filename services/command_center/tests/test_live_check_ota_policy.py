"""``live_check.compare_ota_policy`` / ``check_iam_ota_policy`` against fakes (security t51 c3 S2, prompt 255 item 4).

The extra-attribute simulations name one attribute each, so a hand-edited grant adding a different attribute would still
pass them. This check reads the role's policy back and compares the whole OTA shape. Each test below is one hand edit
of the deployed policy that must FAIL; ``deployment/stacks/tests/test_ui_stack_command_center.py``
``test_live_check_expected_ota_shape_matches_the_synthesized_role`` keeps the expected shape equal to what CDK deploys.
"""
from __future__ import annotations

import copy
import json
import urllib.parse

import pytest

import live_check as lc

_PFX = "arn:aws:dynamodb:us-west-2:123456789012:table/"
CAMPAIGNS = f"{_PFX}cms-staging-ota-campaigns"
STATUS = f"{_PFX}cms-staging-storage-ota-vehicle-status"
BASIC = lc.LAMBDA_BASIC_POLICY
STREAM = f"{STATUS}/stream/2026-01-01T00:00:00.000"
SUB_ARNS = (f"{CAMPAIGNS}/index/status-index", f"{STATUS}/index/campaignId-index", f"{STATUS}/index/vin-index", STREAM)


def _projected(attrs: list[str]) -> dict:
    # As CDK renders it and IAM returns it: one-item lists as bare strings.
    return {"ForAllValues:StringEquals": {"dynamodb:Attributes": attrs},
            "Null": {"dynamodb:Attributes": "false"},
            "StringEqualsIfExists": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"}}


def _deployed() -> dict:
    return {"Version": "2012-10-17", "Statement": [
        {"Action": "dynamodb:Scan", "Effect": "Allow",
         "Resource": [f"{_PFX}cms-staging-storage-vehicles", f"{_PFX}cms-staging-critical-events"]},
        {"Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:BatchGetItem"], "Effect": "Allow",
         "Resource": f"{_PFX}cms-staging-storage-dashboard-metrics-cache",
         "Condition": {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["command_center_manifest",
                                                                             "command_center#*"]}}},
        {"Sid": "CommandCenterOtaCampaignIndex", "Action": "dynamodb:Query", "Effect": "Allow",
         "Resource": f"{CAMPAIGNS}/index/status-index", "Condition": _projected(["campaignId", "status"])},
        {"Sid": "CommandCenterOtaCampaignRows", "Action": "dynamodb:BatchGetItem", "Effect": "Allow",
         "Resource": CAMPAIGNS,
         "Condition": _projected(["campaignId", "status", "haltHistory", "thresholds", "silRun"])},
        {"Sid": "CommandCenterOtaVehicleStatus", "Action": "dynamodb:Query", "Effect": "Allow",
         "Resource": f"{STATUS}/index/campaignId-index",
         "Condition": _projected(["vin", "campaignId", "state", "wave", "updatedAtMs"])},
        {"Action": "s3:GetObject", "Effect": "Allow",
         "Resource": "arn:aws:s3:::cms-staging-athena-results-123456789012-us-east-1/fleet-intelligence/_cache/x"},
    ]}


def _cmp(doc: dict, attached=(BASIC,), extra_inline: dict | None = None) -> dict:
    return lc.compare_ota_policy({"DefaultPolicy": doc, **(extra_inline or {})}, list(attached), CAMPAIGNS, STATUS,
                                 SUB_ARNS)


def _stmt(doc: dict, sid: str) -> dict:
    (st,) = [s for s in doc["Statement"] if s.get("Sid") == sid]
    return st


def test_the_deployed_shape_passes():
    out = _cmp(_deployed())
    assert out["status"] == lc.PASS, out
    assert out["mismatches"] == {} and out["other_statements_on_ota_tables"] == []
    assert "arn:aws" not in json.dumps(out)


def test_an_attribute_the_simulations_do_not_name_fails():
    """The gap c3 S2 names: an extra attribute other than haltHistory / offerId."""
    doc = _deployed()
    _stmt(doc, "CommandCenterOtaCampaignRows")["Condition"]["ForAllValues:StringEquals"][
        "dynamodb:Attributes"].append("signLog")
    out = _cmp(doc)
    assert out["status"] == lc.FAIL and out["mismatches"] == {
        "CommandCenterOtaCampaignRows": ["Condition.ForAllValues:StringEquals"]}


def test_a_dropped_attribute_fails():
    doc = _deployed()
    _stmt(doc, "CommandCenterOtaVehicleStatus")["Condition"]["ForAllValues:StringEquals"][
        "dynamodb:Attributes"].remove("wave")
    assert _cmp(doc)["mismatches"] == {"CommandCenterOtaVehicleStatus": ["Condition.ForAllValues:StringEquals"]}


@pytest.mark.parametrize("op", ["Null", "StringEqualsIfExists", "ForAllValues:StringEquals"])
def test_a_dropped_condition_operator_fails(op):
    doc = _deployed()
    del _stmt(doc, "CommandCenterOtaCampaignIndex")["Condition"][op]
    assert _cmp(doc)["mismatches"] == {"CommandCenterOtaCampaignIndex": [f"Condition.{op}"]}


def test_an_added_condition_key_fails():
    doc = _deployed()
    _stmt(doc, "CommandCenterOtaCampaignIndex")["Condition"]["Null"]["dynamodb:Select"] = "true"
    assert _cmp(doc)["mismatches"] == {"CommandCenterOtaCampaignIndex": ["Condition.Null"]}


def test_a_dropped_condition_fails():
    doc = _deployed()
    del _stmt(doc, "CommandCenterOtaCampaignRows")["Condition"]
    out = _cmp(doc)
    assert out["status"] == lc.FAIL
    assert set(out["mismatches"]["CommandCenterOtaCampaignRows"]) == {
        "Condition.ForAllValues:StringEquals", "Condition.Null", "Condition.StringEqualsIfExists"}


def test_an_added_action_fails():
    doc = _deployed()
    _stmt(doc, "CommandCenterOtaCampaignRows")["Action"] = ["dynamodb:BatchGetItem", "dynamodb:GetItem"]
    assert _cmp(doc)["mismatches"] == {"CommandCenterOtaCampaignRows": ["Action"]}


@pytest.mark.parametrize("res", [f"{CAMPAIGNS}/index/*", f"{CAMPAIGNS}*", "*"])
def test_a_widened_resource_fails(res):
    doc = _deployed()
    _stmt(doc, "CommandCenterOtaCampaignIndex")["Resource"] = res
    assert _cmp(doc)["mismatches"] == {"CommandCenterOtaCampaignIndex": ["Resource"]}


def test_an_extra_field_fails():
    doc = _deployed()
    _stmt(doc, "CommandCenterOtaCampaignIndex")["NotResource"] = "x"
    assert _cmp(doc)["mismatches"]["CommandCenterOtaCampaignIndex"] == ["extra-fields:NotResource"]


def test_a_deny_effect_on_the_sid_fails():
    doc = _deployed()
    _stmt(doc, "CommandCenterOtaVehicleStatus")["Effect"] = "Deny"
    assert _cmp(doc)["mismatches"] == {"CommandCenterOtaVehicleStatus": ["Effect"]}


@pytest.mark.parametrize("res", [CAMPAIGNS, f"{_PFX}cms-staging-ota-*", f"{_PFX}*", "*",
                                 f"{STATUS}/index/*", ["arn:aws:s3:::b/x", f"{STATUS}"],
                                 # Security p255 c1 W1: exact index and stream ARNs, and wildcards after the name.
                                 f"{STATUS}/index/campaignId-index", f"{CAMPAIGNS}/index/status-index",
                                 f"{STATUS}/index/vin-index", f"{STATUS}/stream/2026-01-01T00:00:00.000",
                                 f"{STATUS}/stream/*", f"{CAMPAIGNS}/index/status-*",
                                 f"{_PFX}cms-staging-storage-ota-vehicle-statu?/stream/*",
                                 # Security p255 c2 W1: a wildcard before the table name plus a real index or stream.
                                 "arn:aws:dynamodb:*:123456789012:table/cms-staging-storage-ota-vehicle-status"
                                 "/index/campaignId-index",
                                 "arn:aws:dynamodb:us-west-2:*:table/cms-staging-storage-ota-vehicle-status"
                                 "/index/campaignId-index",
                                 "arn:aws:dynamodb:*:*:table/cms-staging-storage-ota-vehicle-status/index/campaignId-index",
                                 "arn:aws:dynamodb:us-west-2:*:table/cms-staging-storage-ota-vehicle-status"
                                 "/stream/2026-01-01T00:00:00.000",
                                 f"{_PFX}cms-staging-storage-ota-vehicle-*/index/campaignId-index",
                                 f"{_PFX}cms-staging-storage-ota-vehicle-*/stream/2026-01-01T00:00:00.000",
                                 f"{_PFX}cms-staging-storage-ota-vehicle-statu?/index/campaignId-index",
                                 f"{_PFX}cms-staging-ota-camp*/index/status-index",
                                 f"{_PFX}*campaignId-index",
                                 "arn:aws:dynamodb:us-west-2:123456789012:tab*/campaignId-index",
                                 "arn:aws:dynamodb:*:*:table/cms-staging-storage-ota-vehicle-status/backup/*",
                                 "arn:aws:dynamodb:*:*:table/cms-staging-ota-campaigns/export/*",
                                 # Security p255 c3 S1: IAM policy variables.
                                 "arn:aws:dynamodb:${aws:RequestedRegion}:123456789012:table/"
                                 "cms-staging-storage-ota-vehicle-status/index/campaignId-index",
                                 "arn:aws:dynamodb:us-west-2:${aws:PrincipalAccount}:table/"
                                 "cms-staging-storage-ota-vehicle-status/index/campaignId-index",
                                 "arn:${aws:PrincipalPartition}:dynamodb:us-west-2:123456789012:table/"
                                 "cms-staging-storage-ota-vehicle-status",
                                 "arn:aws:dynamodb:us-west-2:${aws:PrincipalAccount, '1'}:table/cms-staging-ota-campaigns",
                                 # Security p255 c4 S1: a '}' inside the default value; an unclosed variable.
                                 "arn:aws:dynamodb:us-west-2:${aws:PrincipalAccount, '}'}:table/cms-staging-ota-campaigns",
                                 "arn:aws:dynamodb:us-west-2:${aws:PrincipalAccount:table/cms-staging-ota-campaigns"])
def test_another_statement_reaching_an_ota_table_fails(res):
    doc = _deployed()
    doc["Statement"].append({"Action": "dynamodb:GetItem", "Effect": "Allow", "Resource": res})
    out = _cmp(doc)
    assert out["status"] == lc.FAIL and out["mismatches"] == {}
    assert out["other_statements_on_ota_tables"] == ["DefaultPolicy#6:-:reaches-an-ota-table"]


def test_the_scan_statement_widened_to_an_ota_table_fails():
    """A hand edit of an existing statement, not a new one."""
    doc = _deployed()
    doc["Statement"][0]["Resource"].append(CAMPAIGNS)
    assert _cmp(doc)["other_statements_on_ota_tables"] == ["DefaultPolicy#0:-:reaches-an-ota-table"]


def test_a_second_inline_policy_reaching_an_ota_table_fails():
    hand = {"Statement": {"Sid": "Hand", "Effect": "Allow", "Action": "dynamodb:*", "Resource": f"{STATUS}"}}
    out = _cmp(_deployed(), extra_inline={"HandAdded": hand})
    assert out["other_statements_on_ota_tables"] == ["HandAdded#0:Hand:reaches-an-ota-table"]


@pytest.mark.parametrize("field", ["NotResource", "NotAction"])
def test_not_resource_or_not_action_allow_fails(field):
    doc = _deployed()
    doc["Statement"].append({"Effect": "Allow", field: "arn:aws:s3:::nothing", "Action": "s3:GetObject"}
                            if field == "NotResource" else {"Effect": "Allow", field: "s3:*", "Resource": "*"})
    assert _cmp(doc)["other_statements_on_ota_tables"] == ["DefaultPolicy#6:-:not-resource-or-not-action"]


def test_a_deny_statement_elsewhere_is_fine():
    doc = _deployed()
    doc["Statement"].append({"Effect": "Deny", "Action": "dynamodb:*", "Resource": "*"})
    assert _cmp(doc)["status"] == lc.PASS


@pytest.mark.parametrize("change", ["missing", "duplicate"])
def test_a_missing_or_duplicated_sid_fails(change):
    doc = _deployed()
    st = _stmt(doc, "CommandCenterOtaVehicleStatus")
    if change == "missing":
        doc["Statement"].remove(st)
    else:
        doc["Statement"].append(copy.deepcopy(st))
    want = 0 if change == "missing" else 2
    assert _cmp(doc)["mismatches"] == {"CommandCenterOtaVehicleStatus": [f"count={want}"]}


def test_a_hand_attached_managed_policy_fails():
    out = _cmp(_deployed(), attached=(BASIC, "arn:aws:iam::aws:policy/AmazonDynamoDBReadOnlyAccess"))
    assert out["status"] == lc.FAIL and out["unexpected_managed_policies"] == ["AmazonDynamoDBReadOnlyAccess"]


def test_no_managed_policy_at_all_is_fine():
    assert _cmp(_deployed(), attached=())["status"] == lc.PASS


# ── the read path ───────────────────────────────────────────────────────────

class _Pages:
    def __init__(self, pages):
        self.pages = pages

    def paginate(self, **kw):
        assert kw == {"RoleName": "cms-staging-ui-CommandCenterRefreshRole-ABC"}
        return iter(self.pages)


class _Iam:
    def __init__(self, inline: dict, attached: list[str], encode: bool):
        self.inline, self.attached, self.encode, self.gets = inline, attached, encode, []

    def get_paginator(self, op):
        names = sorted(self.inline)
        if op == "list_role_policies":  # two pages: the reader must follow both
            return _Pages([{"PolicyNames": names[:1]}, {"PolicyNames": names[1:]}])
        assert op == "list_attached_role_policies"
        return _Pages([{"AttachedPolicies": [{"PolicyArn": a, "PolicyName": a.rsplit("/", 1)[-1]}
                                             for a in self.attached]}])

    def get_role_policy(self, RoleName, PolicyName):
        self.gets.append(PolicyName)
        doc = self.inline[PolicyName]
        return {"PolicyDocument": urllib.parse.quote(json.dumps(doc)) if self.encode else doc}


class _Ddb:
    def describe_table(self, TableName):
        return {"cms-staging-ota-campaigns": {"Table": {
                    "TableArn": CAMPAIGNS,
                    "GlobalSecondaryIndexes": [{"IndexName": "status-index", "IndexArn": f"{CAMPAIGNS}/index/status-index"}]}},
                "cms-staging-storage-ota-vehicle-status": {"Table": {
                    "TableArn": STATUS, "LatestStreamArn": STREAM,
                    "GlobalSecondaryIndexes": [{"IndexName": "campaignId-index",
                                                "IndexArn": f"{STATUS}/index/campaignId-index"}]}}}[TableName]


class _Boto:
    def __init__(self, iam):
        self.iam = iam

    def client(self, name, region_name=None):
        return {"iam": self.iam, "dynamodb": _Ddb()}[name]


_ENV = {"OTA_CAMPAIGNS_TABLE": "cms-staging-ota-campaigns",
        "OTA_VEHICLE_STATUS_TABLE": "cms-staging-storage-ota-vehicle-status"}
_ROLE = "arn:aws:iam::123456789012:role/cms-staging-ui-CommandCenterRefreshRole-ABC"


@pytest.mark.parametrize("encode", [False, True], ids=["dict", "url-encoded"])
def test_check_reads_every_inline_policy_page(encode):
    hand = {"Statement": [{"Effect": "Allow", "Action": "dynamodb:Query", "Resource": f"{CAMPAIGNS}/index/*"}]}
    iam = _Iam({"A-Default": _deployed(), "Z-Hand": hand}, [BASIC], encode)
    out = lc.check_iam_ota_policy(_Boto(iam), _ROLE, _ENV)
    assert iam.gets == ["A-Default", "Z-Hand"]
    assert out["status"] == lc.FAIL and out["other_statements_on_ota_tables"] == ["Z-Hand#0:-:reaches-an-ota-table"]


def test_check_passes_on_the_deployed_shape():
    out = lc.check_iam_ota_policy(_Boto(_Iam({"Default": _deployed()}, [BASIC], True)), _ROLE, _ENV)
    assert out["status"] == lc.PASS, out
    lc.safe_line({"checks": {"sec_iam_ota_policy_shape": out}})  # the record line accepts it


def test_an_unrelated_table_is_not_an_ota_table():
    doc = _deployed()
    doc["Statement"].append({"Action": "dynamodb:Query", "Effect": "Allow",
                             "Resource": [f"{_PFX}cms-staging-ota-campaigns-archive", f"{STATUS}-old/index/x"]})
    assert _cmp(doc)["status"] == lc.PASS


def test_redact_removes_arns_and_account_ids():
    text = ("An error occurred (AccessDenied): User: arn:aws:sts::123456789012:assumed-role/Admin/x is not "
            "authorized to perform: iam:GetRolePolicy on resource: role cms-ui-Role because account 123456789012")
    out = lc.redact(text)
    assert "arn:aws" not in out and "123456789012" not in out and "iam:GetRolePolicy" in out
    lc.safe_line({"detail": out})


@pytest.mark.parametrize("res", ["arn:aws:dynamodb:*:*:table/cms-staging-storage-ota-vehicle-status/index/campaignId-index",
                                 "arn:aws:dynamodb:us-west-2:*:table/cms-staging-storage-ota-vehicle-status"
                                 "/stream/2026-01-01T00:00:00.000",
                                 "arn:aws:dynamodb:*:*:table/cms-staging-ota-campaigns/index/status-index"])
def test_check_probes_the_real_index_and_stream_arns(res):
    """The read path passes DescribeTable's index and stream ARNs, so these wildcard-before-table shapes FAIL."""
    doc = _deployed()
    doc["Statement"].append({"Action": "dynamodb:Query", "Effect": "Allow", "Resource": res})
    out = lc.check_iam_ota_policy(_Boto(_Iam({"Default": doc}, [BASIC], False)), _ROLE, _ENV)
    assert out["status"] == lc.FAIL and out["other_statements_on_ota_tables"] == ["Default#6:-:reaches-an-ota-table"]


def test_policy_variable_escapes_stay_literal():
    """``${*}`` is a literal ``*`` character in IAM, not a wildcard: a table literally named with it is no OTA table."""
    doc = _deployed()
    doc["Statement"].append({"Action": "dynamodb:Query", "Effect": "Allow",
                             "Resource": [f"{_PFX}cms-staging-ota-${{*}}", f"{_PFX}cms-staging-ota-campaign${{?}}"]})
    assert _cmp(doc)["status"] == lc.PASS
