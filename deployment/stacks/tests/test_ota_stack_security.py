# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""OtaStack security properties, one test per property (SDV OTA v1a; RED until T5.2).

Spec 2026-12-10-sdv-ota-v1a: D4, D9, D25 R-C1/R-C13, D26 C1.3, D29, § Security controls
S1, S2, S3, S10, S12. Each test builds ``OtaStack`` alone and reads its template. Until
T5.2 fills the stub, each fails on the missing resource or statement it names.

Synthesized for two (stage, region) pairs so a hardcoded stage or region fails.

Mutations each test must catch once T5.2 lands (spec § Security controls):
  S1  add kms:Sign for another role (on *, key/*, the key's ARN or a literal key ARN); drop the
      key-policy Deny; change its ArnNotEquals value
  S2  widen the car role to ota/*; add s3:ListBucket
  S3  drop the aws:SourceArn (or aws:SourceAccount) condition
  S10 widen the sync role's publish to cms/fleetwise/vehicles/*
  S12 drop the device-policy Deny on the car's own ota/offer topic
  D29 omit one PartiQL action from the table Deny; add a third role to its exception list;
      give OtaStatusProcessor PutItem; add ``authorizations`` to its dynamodb:Attributes list;
      drop its ``Null dynamodb:Attributes false`` condition; add a second key under ArnNotEquals (S1, D29)

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_stack_security.py -v
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
_MAIN_API = _DEPLOYMENT.parent / "modules" / "cms_ui" / "source" / "handlers" / "main_api"
for _dir in (str(_DEPLOYMENT), str(_HERE)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

import aws_cdk  # noqa: E402,F401  (fail, don't skip: a skip would pass vacuously)

from stacks import ota_stack as ota  # noqa: E402
from test_ota_policy_helpers import (  # noqa: E402
    DDB_WRITE_ACTIONS,
    KMS_SIGN_ACTIONS,
    TemplateCtx,
    expand_actions,
    kms_key_sample_arn,
    resource_matches,
    role_statements,
    roles_allowed,
    roles_with_action_on_key,
)

_ACCOUNT = "123456789012"  # AWS documentation placeholder


@dataclass(frozen=True)
class Case:
    stage: str
    region: str

    @property
    def api_role(self) -> str:
        return ota.api_role_name(self.stage, self.region)

    @property
    def status_role(self) -> str:
        return ota.status_role_name(self.stage, self.region)

    @property
    def sync_role(self) -> str:
        return ota.sync_role_name(self.stage, self.region)

    @property
    def car_role(self) -> str:
        return ota.car_role_name(self.stage, self.region)

    @property
    def role_alias_arn(self) -> str:
        return f"arn:aws:iot:{self.region}:{_ACCOUNT}:rolealias/{ota.role_alias_name(self.stage)}"

    @property
    def table_arn(self) -> str:
        return f"arn:aws:dynamodb:{self.region}:{_ACCOUNT}:table/{ota.campaigns_table_name(self.stage)}"

    @property
    def offer_arn(self) -> str:
        return f"arn:aws:iot:{self.region}:{_ACCOUNT}:topic/cms/fleetwise/vehicles/VINSAMPLE00000001/ota/offer"


_CASES = [Case("staging", "us-west-2"), Case("dev", "ap-northeast-1")]


@dataclass
class Synth:
    case: Case
    template: dict
    ctx: TemplateCtx
    roles: dict


@pytest.fixture(scope="module", params=_CASES, ids=lambda c: f"{c.stage}-{c.region}")
def synth(request) -> Synth:
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template

    case = request.param
    app = App()
    stack = ota.OtaStack(app, ota.stack_name(case.stage), stage=case.stage,
                         env=Environment(account=_ACCOUNT, region=case.region))
    tpl = Template.from_stack(stack).to_json()
    return Synth(case, tpl, TemplateCtx(ota.stack_name(case.stage), tpl), role_statements({ota.stack_name(case.stage): tpl}))


def _resources(s: Synth, rtype: str) -> dict:
    return {k: v for k, v in s.template.get("Resources", {}).items() if v.get("Type") == rtype}


def _role_arn_ok(rendered: str, role_name: str) -> bool:
    """A rendered role ARN (tokens are ``*``) that names exactly *role_name*."""
    return rendered.endswith(f":role/{role_name}") and rendered.startswith("arn:")


# C1.2 two keys: the release key (manifests, software headers) and the wave-authorization key. Both carry the
# same S1 protections; every S1 test below runs once per key.
_KEY_IDS = ("OtaSigningKey", "OtaAuthorizationKey")


def _sign_verify_keys(s: Synth) -> list[str]:
    return sorted(k for k, v in _resources(s, "AWS::KMS::Key").items()
                  if v["Properties"].get("KeySpec") == "ECC_NIST_P256"
                  and v["Properties"].get("KeyUsage") == "SIGN_VERIFY")


def _signing_key_logical(s: Synth, which: str = "OtaSigningKey") -> str:
    keys = _sign_verify_keys(s)
    assert len(keys) == 2, f"expected two ECC_NIST_P256 SIGN_VERIFY keys in OtaStack (C1.2), found {len(keys)}"
    (lid,) = [k for k in keys if k.startswith(which) and not k.startswith(which + "Arn")]
    return lid


def _signing_key(s: Synth, which: str = "OtaSigningKey") -> dict:
    return s.template["Resources"][_signing_key_logical(s, which)]


def kms_sign_holders(s: Synth, which: str = "OtaSigningKey") -> dict[str, set[str]]:
    """OtaStack roles that may kms:Sign with the given key (any resource pattern matching it)."""
    sample = kms_key_sample_arn(s.ctx.stack, _signing_key_logical(s, which), s.case.region, _ACCOUNT)
    return roles_with_action_on_key(s.roles, KMS_SIGN_ACTIONS, sample)


def _role_statements(s: Synth, name: str) -> list[dict]:
    assert name in s.roles, f"role {name!r} missing from OtaStack (roles: {sorted(s.roles)})"
    return s.roles[name]


def _as_list(v):
    return v if isinstance(v, list) else [v]


# ---------------------------------------------------------------- S1 signing key

@pytest.mark.parametrize("which", _KEY_IDS)
def test_s1_key_policy_denies_kms_sign_unless_principal_is_ota_api_role(synth, which):
    key = _signing_key(synth, which)
    stmts = key["Properties"]["KeyPolicy"]["Statement"]
    denies = [st for st in stmts if st.get("Effect") == "Deny"
              and expand_actions(st.get("Action", []), ["kms:Sign"])
              and st.get("Principal") in ("*", {"AWS": "*"})]
    assert len(denies) == 1, f"expected one key-policy Deny on kms:Sign for Principal *, found {len(denies)}"
    cond = denies[0].get("Condition") or {}
    assert set(cond) == {"ArnNotEquals"}, f"Deny condition must be ArnNotEquals only, got {sorted(cond)}"
    # Keys inside one operator are ANDed: an extra key would narrow when the Deny applies.
    assert set(cond["ArnNotEquals"]) == {"aws:PrincipalArn"}, (
        f"ArnNotEquals must hold only aws:PrincipalArn, got {sorted(cond['ArnNotEquals'])}")
    vals = _as_list(cond["ArnNotEquals"].get("aws:PrincipalArn"))
    rendered = [synth.ctx.render(v) for v in vals]
    assert len(rendered) == 1 and _role_arn_ok(rendered[0], synth.case.api_role), (
        f"ArnNotEquals aws:PrincipalArn must be exactly the OTA API role {synth.case.api_role}, got {rendered}")


@pytest.mark.parametrize("which", _KEY_IDS)
def test_key_policy_denies_every_direct_create_grant(synth, which):
    """PO call 50a (security review p420 S1): no principal, the account root included, creates a grant on a signing
    key except a KMS-integrated service acting for it. ``BoolIfExists`` false: a direct call carries no
    ``kms:GrantIsForAWSResource``, and an absent key must count as a direct call (``Bool`` would skip the Deny)."""
    stmts = _signing_key(synth, which)["Properties"]["KeyPolicy"]["Statement"]
    (deny,) = [st for st in stmts if st.get("Sid") == "NoDirectGrants"]
    assert deny["Effect"] == "Deny"
    assert deny["Principal"] in ("*", {"AWS": "*"})
    assert _as_list(deny["Action"]) == ["kms:CreateGrant"]
    assert deny["Resource"] == "*"
    assert deny["Condition"] == {"BoolIfExists": {"kms:GrantIsForAWSResource": "false"}}


def test_s1_no_iam_statement_grants_kms_sign_on_star(synth):
    api = _role_statements(synth, synth.case.api_role)
    sign = [st for st in api if st["Effect"] == "Allow" and expand_actions(st.get("Action", []), ["kms:Sign"])]
    assert sign, "OTA API role has no kms:Sign grant (it is the only signer, S1)"
    for role, stmts in synth.roles.items():
        for st in stmts:
            if st["Effect"] != "Allow" or not ("*" in st.get("Resource", []) or "NotResource" in st):
                continue
            if "Action" in st:
                grants = bool(expand_actions(st["Action"], ["kms:Sign"]))
            else:
                grants = not expand_actions(st.get("NotAction", []), ["kms:Sign"])
            assert not grants, f"{role} holds kms:Sign on * ({st.get('Action') or st.get('NotAction')})"


@pytest.mark.parametrize("which", _KEY_IDS)
def test_s1_only_the_api_role_holds_kms_sign_on_the_key(synth, which):
    """D30: kms:Sign on the key's ARN, key/*, * or a literal key ARN, for any role but the API role, fails."""
    holders = kms_sign_holders(synth, which)
    assert synth.case.api_role in holders, "OTA API role cannot kms:Sign with the signing key"
    others = sorted(r for r in holders if r != synth.case.api_role)
    assert not others, f"roles other than {synth.case.api_role} hold kms:Sign on the signing key: {others}"


# ---------------------------------------------------------------- S2 car role scope

_ARTIFACT_SUFFIX = "/ota/artifacts/${credentials-iot:ThingTypeName}/*"
_ARTIFACT_RE = re.compile(r"^arn:[^:]+:s3:::[^*/:]+" + re.escape(_ARTIFACT_SUFFIX) + "$")


def test_s2_car_role_reads_only_its_model_artifacts(synth):
    stmts = [st for st in _role_statements(synth, synth.case.car_role) if st["Effect"] == "Allow"]
    assert stmts, f"car role {synth.case.car_role} has no Allow statement"
    for st in stmts:
        assert st.get("Action") == ["s3:GetObject"], f"car role action must be s3:GetObject only, got {st.get('Action')}"
        assert "Resource" in st and st["Resource"], "car role statement has no Resource"
        for r in st["Resource"]:
            assert _ARTIFACT_RE.match(r), f"car role resource must be <bucket>{_ARTIFACT_SUFFIX}, got {r}"


def test_s2_car_role_has_no_list_bucket(synth):
    stmts = _role_statements(synth, synth.case.car_role)
    assert stmts, f"car role {synth.case.car_role} has no statements"
    for st in stmts:
        if st["Effect"] == "Allow":
            assert not expand_actions(st.get("Action", ["*"]) if "Action" in st else ["*"], ["s3:ListBucket"]), (
                f"car role must not hold s3:ListBucket ({st.get('Action')})")


# ---------------------------------------------------------------- S3 car role trust

def _car_role_resource(s: Synth) -> dict:
    roles = [v for v in _resources(s, "AWS::IAM::Role").values()
             if s.ctx.render(v["Properties"].get("RoleName", "")) == s.case.car_role]
    assert len(roles) == 1, f"car role {s.case.car_role} missing from OtaStack"
    return roles[0]


def _role_alias_arn_ok(rendered: str, case: Case) -> bool:
    """The literal alias ARN, or its rendered ``Fn::GetAtt``/``Fn::Join`` shape (tokens are ``*``)."""
    m = re.fullmatch(r"arn:([^:]+):iot:([^:]+):([^:]+):rolealias/(.+)", rendered)
    return bool(m) and m.group(1) in ("aws", "*") and m.group(2) in (case.region, "*") \
        and m.group(3) in (_ACCOUNT, "*") and m.group(4) == ota.role_alias_name(case.stage)


def test_s3_car_role_trust_is_credential_provider_bound_to_role_alias_and_account(synth):
    trust = _car_role_resource(synth)["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert len(trust) == 1, f"car role trust must have one statement, got {len(trust)}"
    st = trust[0]
    assert st["Principal"] == {"Service": "credentials.iot.amazonaws.com"}
    cond = st.get("Condition") or {}
    arns = [synth.ctx.render(v) for op in ("ArnEquals", "StringEquals")
            for v in _as_list((cond.get(op) or {}).get("aws:SourceArn", []))]
    accounts = [synth.ctx.render(v) for v in _as_list((cond.get("StringEquals") or {}).get("aws:SourceAccount", []))]
    assert len(arns) == 1 and _role_alias_arn_ok(arns[0], synth.case), (
        f"aws:SourceArn must be the role alias ARN {synth.case.role_alias_arn}, got {arns}")
    assert accounts == [_ACCOUNT], f"aws:SourceAccount must be the account, got {accounts}"


def test_s3_role_alias_names_the_car_role(synth):
    aliases = list(_resources(synth, "AWS::IoT::RoleAlias").values())
    assert len(aliases) == 1, f"expected one IoT role alias in OtaStack, found {len(aliases)}"
    props = aliases[0]["Properties"]
    assert props.get("RoleAlias") == ota.role_alias_name(synth.case.stage)
    assert _role_arn_ok(synth.ctx.render(props.get("RoleArn")), synth.case.car_role)


# ---------------------------------------------------------------- S10 sync role publish

def test_s10_sync_role_publish_resource_is_exactly_ota_offer(synth):
    stmts = _role_statements(synth, synth.case.sync_role)
    iot = [st for st in stmts if st["Effect"] == "Allow" and any(a.lower().startswith(("iot:", "*")) for a in st.get("Action", []))]
    assert iot, f"sync role {synth.case.sync_role} has no iot:Publish grant"
    for st in iot:
        assert st["Action"] == ["iot:Publish"], f"sync role IoT actions must be iot:Publish only, got {st['Action']}"
        assert len(st["Resource"]) == 1 and st["Resource"][0].endswith(":" + ota.OFFER_TOPIC_RESOURCE) \
            and st["Resource"][0].startswith("arn:") and st["Resource"][0].count(":") == 5, (
                f"sync role publish resource must be exactly ...:{ota.OFFER_TOPIC_RESOURCE}, got {st['Resource']}")


# ---------------------------------------------------------------- S10/S12 device policy

def _device_policy(stage: str) -> dict:
    if str(_MAIN_API) not in sys.path:
        sys.path.insert(0, str(_MAIN_API))
    from iot_device_policy import render_device_policy
    return render_device_policy(stage)


@pytest.mark.parametrize("stage", ["staging", "dev"])
def test_s10_device_policy_allows_assume_role_with_certificate_on_ota_role_alias(stage):
    # The OTA alias, plus (p481, spec 2026-12-23-fwe-python-custom-functions D6) the campaign scripts alias. No other.
    from stacks import campaign_scripts
    want = [f"arn:aws:iot:*:*:rolealias/{ota.role_alias_name(stage)}",
            f"arn:aws:iot:*:*:rolealias/{campaign_scripts.role_alias_name(stage)}"]
    stmts = [st for st in _device_policy(stage)["Statement"] if st["Effect"] == "Allow"
             and "iot:AssumeRoleWithCertificate" in _as_list(st["Action"])]
    assert len(stmts) == 1, "device policy has no iot:AssumeRoleWithCertificate statement"
    assert _as_list(stmts[0]["Action"]) == ["iot:AssumeRoleWithCertificate"]
    assert _as_list(stmts[0]["Resource"]) == want, f"resource must be {want}, got {stmts[0]['Resource']}"


@pytest.mark.parametrize("stage", ["staging", "dev"])
def test_s12_device_policy_denies_publishing_to_own_ota_offer(stage):
    own_offer = "arn:aws:iot:us-west-2:123456789012:topic/cms/fleetwise/vehicles/VINSAMPLE00000001/ota/offer"
    denies = [st for st in _device_policy(stage)["Statement"] if st["Effect"] == "Deny"
              and expand_actions(_as_list(st.get("Action", [])), ["iot:Publish"])
              and not st.get("Condition") and resource_matches(own_offer, _as_list(st.get("Resource", [])))]
    assert denies, "device policy must Deny iot:Publish on the car's own .../ota/offer topic"


# ---------------------------------------------------------------- D29 campaigns table

def _campaigns_table(s: Synth) -> dict:
    tables = [v for v in _resources(s, "AWS::DynamoDB::Table").values()
              if v["Properties"].get("TableName") == ota.campaigns_table_name(s.case.stage)]
    assert len(tables) == 1, f"table {ota.campaigns_table_name(s.case.stage)} missing from OtaStack"
    return tables[0]


def _table_write_denies(s: Synth) -> list[dict]:
    pol = (_campaigns_table(s)["Properties"].get("ResourcePolicy") or {}).get("PolicyDocument") or {}
    return [st for st in _as_list(pol.get("Statement", []))
            if st.get("Effect") == "Deny" and st.get("Principal") in ("*", {"AWS": "*"})
            and expand_actions(_as_list(st.get("Action", [])), DDB_WRITE_ACTIONS)]


def test_d29_campaigns_table_deny_lists_all_seven_write_actions(synth):
    denies = _table_write_denies(synth)
    assert len(denies) == 1, f"expected one resource-policy write Deny on the campaigns table, found {len(denies)}"
    got = expand_actions(_as_list(denies[0]["Action"]), DDB_WRITE_ACTIONS)
    assert got == set(DDB_WRITE_ACTIONS), f"Deny misses {sorted(set(DDB_WRITE_ACTIONS) - got)}"


def test_d29_campaigns_table_deny_exempts_only_ota_api_and_status_roles(synth):
    denies = _table_write_denies(synth)
    assert len(denies) == 1, "campaigns table has no resource-policy write Deny"
    cond = denies[0].get("Condition") or {}
    assert set(cond) == {"ArnNotEquals"}, f"Deny condition must be ArnNotEquals only, got {sorted(cond)}"
    assert set(cond["ArnNotEquals"]) == {"aws:PrincipalArn"}, (
        f"ArnNotEquals must hold only aws:PrincipalArn, got {sorted(cond['ArnNotEquals'])}")
    vals = sorted(synth.ctx.render(v) for v in _as_list(cond["ArnNotEquals"].get("aws:PrincipalArn", [])))
    assert len(vals) == 2, f"exception list must name exactly two roles, got {vals}"
    assert any(_role_arn_ok(v, synth.case.api_role) for v in vals), f"OTA API role missing from {vals}"
    assert any(_role_arn_ok(v, synth.case.status_role) for v in vals), f"OtaStatusProcessor role missing from {vals}"


# ---------------------------------------------------------------- W1 software bundles and catalog tables
# Security cycle 1 W1: the D29 closure applied to the two tables PROD signing trusts; only the OTA API writes them.

_SW_TABLES = {"sw-bundles": ota.sw_bundles_table_name, "sw-catalog": ota.sw_catalog_table_name}


def _named_table_write_denies(s: Synth, name: str) -> list[dict]:
    tables = [v for v in _resources(s, "AWS::DynamoDB::Table").values() if v["Properties"].get("TableName") == name]
    assert len(tables) == 1, f"table {name} missing from OtaStack"
    pol = (tables[0]["Properties"].get("ResourcePolicy") or {}).get("PolicyDocument") or {}
    return [st for st in _as_list(pol.get("Statement", []))
            if st.get("Effect") == "Deny" and st.get("Principal") in ("*", {"AWS": "*"})
            and expand_actions(_as_list(st.get("Action", [])), DDB_WRITE_ACTIONS)]


@pytest.mark.parametrize("table", sorted(_SW_TABLES))
def test_w1_software_table_deny_lists_all_seven_write_actions(synth, table):
    name = _SW_TABLES[table](synth.case.stage)
    denies = _named_table_write_denies(synth, name)
    assert len(denies) == 1, f"expected one resource-policy write Deny on {name}, found {len(denies)}"
    got = expand_actions(_as_list(denies[0]["Action"]), DDB_WRITE_ACTIONS)
    assert got == set(DDB_WRITE_ACTIONS), f"{name} Deny misses {sorted(set(DDB_WRITE_ACTIONS) - got)}"
    res = [synth.ctx.render(r) for r in _as_list(denies[0].get("Resource", []))]
    assert res == [f"arn:*:dynamodb:{synth.case.region}:{_ACCOUNT}:table/{name}"]  # partition renders as *, f"{name} Deny resource: {res}"


@pytest.mark.parametrize("table", sorted(_SW_TABLES))
def test_w1_software_table_deny_exempts_only_the_ota_api_role(synth, table):
    name = _SW_TABLES[table](synth.case.stage)
    denies = _named_table_write_denies(synth, name)
    assert len(denies) == 1, f"{name} has no resource-policy write Deny"
    cond = denies[0].get("Condition") or {}
    assert set(cond) == {"ArnNotEquals"}, f"Deny condition must be ArnNotEquals only, got {sorted(cond)}"
    assert set(cond["ArnNotEquals"]) == {"aws:PrincipalArn"}, (
        f"ArnNotEquals must hold only aws:PrincipalArn, got {sorted(cond['ArnNotEquals'])}")
    vals = [synth.ctx.render(v) for v in _as_list(cond["ArnNotEquals"].get("aws:PrincipalArn", []))]
    assert len(vals) == 1 and _role_arn_ok(vals[0], synth.case.api_role), (
        f"{name} exception list must name only the OTA API role, got {vals}")


@pytest.mark.parametrize("table", sorted(_SW_TABLES))
def test_w1_only_the_ota_api_role_writes_the_software_table_in_ota_stack(synth, table):
    arn = f"arn:aws:dynamodb:{synth.case.region}:{_ACCOUNT}:table/{_SW_TABLES[table](synth.case.stage)}"
    found = roles_allowed(synth.roles, DDB_WRITE_ACTIONS, arn)
    assert set(found) == {synth.case.api_role}, f"OtaStack roles that can write {arn}: {found}"


def test_d29_status_processor_gets_update_item_only_on_campaigns_table(synth):
    stmts = _role_statements(synth, synth.case.status_role)
    granted = set()
    for st in stmts:
        if st["Effect"] == "Allow" and resource_matches(synth.case.table_arn, st.get("Resource", [])):
            granted |= expand_actions(st.get("Action", []), DDB_WRITE_ACTIONS)
    assert granted == {"dynamodb:UpdateItem"}, f"OtaStatusProcessor write actions on the table: {sorted(granted)}"


# D29: the only attributes OtaStatusProcessor may write, plus the table key ``campaignId``, which
# ``dynamodb:Attributes`` must name or DynamoDB refuses every UpdateItem (review G5 cycle 1, Critical).
_D29_STATUS_ATTRIBUTES = {"status", "haltHistory", "WAVE_READY#*"}
_D29_KEY_ATTRIBUTE = "campaignId"


def test_d29_status_processor_update_item_is_limited_to_d29_attributes(synth):
    stmts = [st for st in _role_statements(synth, synth.case.status_role)
             if st["Effect"] == "Allow" and resource_matches(synth.case.table_arn, st.get("Resource", []))
             and expand_actions(st.get("Action", []), DDB_WRITE_ACTIONS)]
    assert stmts, "OtaStatusProcessor has no write statement on the campaigns table"
    for st in stmts:
        cond = st.get("Condition") or {}
        like = (cond.get("ForAllValues:StringLike") or {}).get("dynamodb:Attributes")
        assert like is not None, f"UpdateItem statement lacks ForAllValues:StringLike dynamodb:Attributes: {cond}"
        names = {synth.ctx.render(v) for v in _as_list(like)}
        expected = _D29_STATUS_ATTRIBUTES | {_D29_KEY_ATTRIBUTE}
        assert names == expected, f"dynamodb:Attributes must be exactly {sorted(expected)}, got {sorted(names)}"
        returns = (cond.get("StringEqualsIfExists") or {}).get("dynamodb:ReturnValues")
        assert returns == "NONE", (
            f'UpdateItem statement lacks StringEqualsIfExists {{"dynamodb:ReturnValues": "NONE"}}: {cond}')
        # ForAllValues over an empty set is true: without this, an UpdateItem naming no attribute
        # (no update expression) could create a key-only row.
        null = (cond.get("Null") or {}).get("dynamodb:Attributes")
        assert null == "false", f'UpdateItem statement lacks Null {{"dynamodb:Attributes": "false"}}: {cond}'


# ---------------------------------------------------------------- C1.2 two keys

def _key_policy_principals(key: dict) -> list:
    return [st.get("Principal") for st in key["Properties"]["KeyPolicy"]["Statement"]]


def test_c12_two_keys_have_the_same_policy(synth):
    """The wave-authorization key is as narrow as the release key: same statements (exact principals, the Deny)."""
    a, b = (_signing_key(synth, w) for w in _KEY_IDS)
    assert a["Properties"]["KeyPolicy"] == b["Properties"]["KeyPolicy"]
    assert a.get("DeletionPolicy") == b.get("DeletionPolicy") == "Retain"


@pytest.mark.parametrize("which", _KEY_IDS)
def test_c12_key_policy_principals_are_exact(synth, which):
    """Only the account root (the default admin statement) and the two Denies' ``*``; no other principal."""
    rendered = []
    for p in _key_policy_principals(_signing_key(synth, which)):
        aws = p.get("AWS") if isinstance(p, dict) else p
        rendered.append(aws if aws == "*" else synth.ctx.render(aws))
    # The partition renders as ``*`` (a pseudo parameter); the account is the literal one.
    assert sorted(rendered) == sorted(["*", "*", f"arn:*:iam::{_ACCOUNT}:root"]), rendered


def _api_env(s: Synth) -> dict:
    (fn,) = [v["Properties"] for v in _resources(s, "AWS::Lambda::Function").values()
             if (v["Properties"].get("Environment") or {}).get("Variables", {}).get("OTA_SIGNING_KEY_ID")]
    return fn["Environment"]["Variables"]


def test_c12_api_signs_manifests_and_authorizations_with_different_keys(synth):
    env = _api_env(synth)
    assert env["OTA_SIGNING_KEY_ID"] == {"Fn::GetAtt": [_signing_key_logical(synth, "OtaSigningKey"), "Arn"]}
    assert env["OTA_AUTHORIZATION_KEY_ID"] == {
        "Fn::GetAtt": [_signing_key_logical(synth, "OtaAuthorizationKey"), "Arn"]}


def test_c12_both_key_arns_are_stack_outputs(synth):
    """The car's provisioning reads them (deployment/scripts/ota_car_trust_config.py)."""
    outs = synth.template.get("Outputs") or {}
    for out, which in (("OtaSigningKeyArn", "OtaSigningKey"), ("OtaAuthorizationKeyArn", "OtaAuthorizationKey")):
        assert outs[out]["Value"] == {"Fn::GetAtt": [_signing_key_logical(synth, which), "Arn"]}, out


def test_c12_release_key_keeps_its_deployed_logical_id(synth):
    """The release key is RETAIN and already deployed as ``OtaSigningKeyB247590E``: a construct rename would create a
    new key (new trust anchor) and orphan the old one, so the exact logical ID is pinned."""
    assert "OtaSigningKeyB247590E" in _sign_verify_keys(synth)
    assert _signing_key(synth, "OtaSigningKey") is synth.template["Resources"]["OtaSigningKeyB247590E"]
