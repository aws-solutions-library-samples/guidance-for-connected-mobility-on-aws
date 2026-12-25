# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``OwnerAttributeGrantAspect``: a statement naming owner attributes reaches only a role built for a listed reader
(spec D12; p464 G2 security review S2 and cycle 2; G3 T4)."""
import copy

import pytest
from aws_cdk import App, Aspects, Environment, Stack
from aws_cdk import aws_iam as iam
from constructs import Construct

import cms_platform
from cms_platform.aspects import OwnerAttributeGrantAspect
from cms_platform.aspects.owner_attributes import owner_fields
from cms_platform.errors import PlatformContextError

# An aspect's exception reaches Python through the jsii kernel as a RuntimeError carrying the message.
REFUSED = (PlatformContextError, RuntimeError)

ACCOUNT = "123456789012"
REGION = "us-west-2"
READER = "sdv/segments-evaluator"
CONTEXT = {
    "modules/sdv/segments/ready": None, "modules/sdv/segments/assignments-table": None,
    "modules/sdv/segments/segments-table": None, "modules/sdv/segments/audit-table": None,
    "mqtt/topic-schemes": "cms", "signal-extension-branch": "CMS",
}


def _contract(readers=()):
    contract = copy.deepcopy(cms_platform.load_contract())
    contract["vehicleAttributes"]["ownerAttributeReaders"] = list(readers)
    return contract


def _stack():
    app = App()
    return app, Stack(app, "OwnerAspectTest", env=Environment(account=ACCOUNT, region=REGION))


def _statement(attributes, operator="ForAllValues:StringEquals", key="dynamodb:Attributes"):
    return iam.PolicyStatement(actions=["dynamodb:GetItem"], resources=["*"],
                               conditions={operator: {key: attributes}})


def _role(scope, cid="Role"):
    return iam.Role(scope, cid, assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"))


def _synth(app, contract):
    Aspects.of(app).add(OwnerAttributeGrantAspect(contract))
    app.synth()


def _module(stack, module_id="sdv"):
    platform = cms_platform.CmsPlatform.from_stage(stack, "test", region=REGION, extension_context=dict(CONTEXT))
    return cms_platform.CmsModule(stack, "Sdv", platform=platform, module_id=module_id)


def test_owner_fields_are_attributes_and_in_service_date():
    assert owner_fields(cms_platform.load_contract()) == {"attributes", "inServiceDate"}


@pytest.mark.parametrize("field", ["attributes", "inServiceDate"])
def test_a_hand_written_statement_on_an_unlisted_role_fails_synth(field):
    app, stack = _stack()
    _role(stack).add_to_policy(_statement(["vin", field]))
    with pytest.raises(REFUSED, match="not built for a reader"):
        _synth(app, _contract())


@pytest.mark.parametrize("operator,key", [("ForAnyValue:StringLike", "dynamodb:Attributes"),
                                          ("StringEquals", "DynamoDB:Attributes")])
def test_any_operator_and_key_case_counts(operator, key):
    app, stack = _stack()
    _role(stack).add_to_policy(_statement(["inServiceDate"], operator=operator, key=key))
    with pytest.raises(REFUSED):
        _synth(app, _contract())


def test_a_managed_policy_fails_too():
    app, stack = _stack()
    iam.ManagedPolicy(stack, "Mp", statements=[_statement(["attributes"])], roles=[_role(stack)])
    with pytest.raises(REFUSED, match="not built for a reader"):
        _synth(app, _contract())


def test_an_inline_role_policy_fails_too():
    app, stack = _stack()
    iam.Role(stack, "Inline", assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
             inline_policies={"p": iam.PolicyDocument(statements=[_statement(["attributes"])])})
    with pytest.raises(REFUSED, match="not built for a reader"):
        _synth(app, _contract())


def test_a_policy_on_a_user_fails():
    app, stack = _stack()
    iam.Policy(stack, "P", statements=[_statement(["attributes"])], users=[iam.User(stack, "U")])
    with pytest.raises(REFUSED, match="user or group"):
        _synth(app, _contract())


def test_a_policy_on_an_imported_role_fails():
    app, stack = _stack()
    imported = iam.Role.from_role_name(stack, "Imported", "some-role")
    iam.Policy(stack, "P", statements=[_statement(["attributes"])], roles=[imported])
    with pytest.raises(REFUSED, match="not a role built in this stack"):
        _synth(app, _contract())


def test_a_statement_without_owner_fields_passes():
    app, stack = _stack()
    _role(stack).add_to_policy(_statement(["vin", "plant", "fleetType"]))
    _synth(app, _contract())


def test_a_role_built_for_a_listed_reader_passes():
    app, stack = _stack()
    module = _module(stack)
    _role(Construct(module, "segments-evaluator")).add_to_policy(_statement(["attributes"]))
    _synth(app, _contract([READER]))


def test_the_reader_string_alone_is_not_enough():
    """A role outside the module, even named after the reader, is refused: the path decides, not a string."""
    app, stack = _stack()
    _module(stack)
    _role(Construct(stack, "segments-evaluator")).add_to_policy(_statement(["attributes"]))
    with pytest.raises(REFUSED, match="not built for a reader"):
        _synth(app, _contract([READER]))


def test_a_role_in_the_module_but_not_under_the_reader_construct_fails():
    app, stack = _stack()
    module = _module(stack)
    _role(Construct(module, "other-job")).add_to_policy(_statement(["attributes"]))
    with pytest.raises(REFUSED, match="not built for a reader"):
        _synth(app, _contract([READER]))


def test_the_reader_construct_under_the_wrong_module_fails():
    app, stack = _stack()
    module = _module(stack, module_id="fleet")
    _role(Construct(module, "segments-evaluator")).add_to_policy(_statement(["attributes"]))
    with pytest.raises(REFUSED, match="not built for a reader"):
        _synth(app, _contract([READER]))


def test_the_shipped_contract_refuses_every_owner_statement():
    app, stack = _stack()
    module = _module(stack)
    _role(Construct(module, "segments-evaluator")).add_to_policy(_statement(["attributes"]))
    with pytest.raises(REFUSED):
        _synth(app, cms_platform.load_contract())


@pytest.mark.parametrize("readers", ["sdv/segments-evaluator", ["no-slash"], [3]])
def test_a_malformed_reader_list_refuses(readers):
    contract = _contract()
    contract["vehicleAttributes"]["ownerAttributeReaders"] = readers
    with pytest.raises(PlatformContextError):
        OwnerAttributeGrantAspect(contract)


def test_a_core_role_named_by_its_exact_path_passes():
    app, stack = _stack()
    _role(Construct(stack, "Coverage"), "ServiceRole").add_to_policy(_statement(["attributes", "inServiceDate"]))
    Aspects.of(app).add(OwnerAttributeGrantAspect(_contract(), core_role_paths=["OwnerAspectTest/Coverage/ServiceRole"]))
    app.synth()


@pytest.mark.parametrize("path", ["OwnerAspectTest/Coverage", "OwnerAspectTest/Coverage/ServiceRol",
                                  "OwnerAspectTest/Other/ServiceRole"])
def test_a_core_path_must_match_the_role_exactly(path):
    app, stack = _stack()
    _role(Construct(stack, "Coverage"), "ServiceRole").add_to_policy(_statement(["attributes"]))
    _role(Construct(stack, "Other"), "ServiceRole")
    Aspects.of(app).add(OwnerAttributeGrantAspect(_contract(), core_role_paths=[path]))
    with pytest.raises(REFUSED, match="not built for a reader"):
        app.synth()


@pytest.mark.parametrize("paths", [[""], ["a/"], [3]])
def test_malformed_core_paths_refuse(paths):
    with pytest.raises(PlatformContextError):
        OwnerAttributeGrantAspect(_contract(), core_role_paths=paths)


@pytest.mark.parametrize("operator,values", [
    ("ForAllValues:StringLike", ["*"]),
    ("ForAllValues:StringLike", ["vin", "inService*"]),
    ("ForAllValues:StringLike", ["attr?butes"]),
    ("ForAllValues:StringNotEquals", ["vin"]),
    ("StringNotLike", ["vin"]),
    ("ForAllValues:StringEqualsIgnoreCase", ["INSERVICEDATE"]),
    ("ForAllValues:StringLike", ["ATTRIB*"]),
])
def test_wildcards_and_negated_operators_fail_closed(operator, values):
    """Review p464 G3 B c1 W1: a wildcard matching an owner field, or a negated operator, allows owner fields."""
    app, stack = _stack()
    _role(stack).add_to_policy(_statement(values, operator=operator))
    with pytest.raises(REFUSED, match="not built for a reader"):
        _synth(app, _contract())


def test_a_wildcard_matching_no_owner_field_passes():
    app, stack = _stack()
    _role(stack).add_to_policy(_statement(["vin", "pl*nt", "ecu*"], operator="ForAllValues:StringLike"))
    _synth(app, _contract())


def test_a_cfn_role_policy_fails_too():
    app, stack = _stack()
    role = _role(stack)
    iam.CfnRolePolicy(stack, "Rp", role_name=role.role_name, policy_name="p",
                      policy_document=iam.PolicyDocument(statements=[_statement(["attributes"])]).to_json())
    with pytest.raises(REFUSED, match="not built for a reader"):
        _synth(app, _contract())


def test_a_cfn_role_policy_on_a_role_name_string_fails():
    app, stack = _stack()
    iam.CfnRolePolicy(stack, "Rp", role_name="some-role", policy_name="p",
                      policy_document=iam.PolicyDocument(statements=[_statement(["attributes"])]).to_json())
    with pytest.raises(REFUSED, match="not a role built in this stack"):
        _synth(app, _contract())


@pytest.mark.parametrize("kind", ["user", "group"])
def test_cfn_user_and_group_policies_fail(kind):
    app, stack = _stack()
    doc = iam.PolicyDocument(statements=[_statement(["inServiceDate"])]).to_json()
    if kind == "user":
        iam.CfnUserPolicy(stack, "Up", user_name="u", policy_name="p", policy_document=doc)
    else:
        iam.CfnGroupPolicy(stack, "Gp", group_name="g", policy_name="p", policy_document=doc)
    with pytest.raises(REFUSED, match="user or group"):
        _synth(app, _contract())
