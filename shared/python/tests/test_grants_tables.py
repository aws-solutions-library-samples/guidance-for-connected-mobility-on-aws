# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Table, topic and event grant helpers (spec 2026-12-17-platform-core-modules, D4, D7 item 3, Design § 10).

Expected attribute lists are restated rather than derived, so a catalogue change shows up here. One test also
derives the list from the fields ``resolve`` actually reads, so the grant and the resolver can't drift apart.
"""
import ast
import copy
from pathlib import Path

import pytest
from aws_cdk import App, Environment, Stack
from aws_cdk import aws_lambda as lambda_

import cms_platform
from cms_platform import grants_tables

STAGE = "test"
ACCOUNT = "123456789012"
REGION = "us-west-2"
PACKAGE = Path(cms_platform.__file__).resolve().parent

DEFAULT_ATTRIBUTES = sorted([
    # catalogue stored top-level fields (attributes and families), owner fields excluded
    "make", "model", "year", "bodyType", "powertrain", "batteryCapacityKwh", "plant", "buildDate", "market", "trim",
    "fleetType", "testVehicle", "silBench", "ecuHardware",
    # trimOverride containers
    "trims",
    # join keys
    "vin", "vehicleId", "modelManifestName", "modelManifestVersion", "fleetId",
    # model-manifest primary key
    "pk", "sk",
])
OWNER_ATTRIBUTES = ["attributes", "inServiceDate"]


# A test-only reader; the shipped contract lists none (test_shipped_contract_lists_no_owner_attribute_reader).
READER = "sdv/segments-evaluator"


def _setup():
    stack = Stack(App(), "GrantsTablesTest", env=Environment(account=ACCOUNT, region=REGION))
    platform = cms_platform.CmsPlatform.from_stage(stack, STAGE, region=REGION, extension_context={
        "modules/sdv/segments/ready": None, "modules/sdv/segments/assignments-table": None,
        "modules/sdv/segments/segments-table": None, "modules/sdv/segments/audit-table": None,
        "mqtt/topic-schemes": "cms", "signal-extension-branch": "CMS",
    })
    fn = lambda_.Function(stack, "Fn", runtime=lambda_.Runtime.PYTHON_3_12, handler="index.handler",
                          code=lambda_.Code.from_inline("def handler(event, context):\n    return None\n"))
    return stack, platform, fn


def _flat(stack, node) -> str:
    """Render a resolved CloudFormation value as a string: ``Ref`` -> ``${Name}``, joins concatenated."""
    if isinstance(node, str):
        return node
    if isinstance(node, dict) and "Ref" in node:
        return "${" + node["Ref"] + "}"
    if isinstance(node, dict) and "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        return sep.join(_flat(stack, p) for p in parts)
    raise AssertionError(f"unexpected CloudFormation value {node!r}")


def _json(stack, statement) -> dict:
    return stack.resolve(statement.to_statement_json())


def _resources(stack, statement) -> list[str]:
    body = _json(stack, statement)
    res = body["Resource"]
    return [_flat(stack, r) for r in (res if isinstance(res, list) else [res])]


def _param_ref(stack, name: str) -> str:
    """``${<logical id>}`` of the SSM parameter-value CFN parameter for ``/platform/test/<name>``."""
    template = App.of(stack).synth().get_stack_by_name(stack.stack_name).template
    matches = [k for k, v in template["Parameters"].items() if v.get("Default") == f"/platform/{STAGE}/{name}"]
    assert len(matches) == 1, (name, template["Parameters"])
    return "${" + matches[0] + "}"


def _table(stack, name: str) -> str:
    return f"arn:${{AWS::Partition}}:dynamodb:{REGION}:{ACCOUNT}:table/{_param_ref(stack, name)}"


def _actions(stack, statement) -> list[str]:
    a = _json(stack, statement)["Action"]
    return sorted(a if isinstance(a, list) else [a])


# Table grants


def test_grant_read_vehicles_exact_statement():
    stack, platform, fn = _setup()
    st = cms_platform.grant_read_vehicles(fn, platform)
    body = _json(stack, st)
    assert body["Effect"] == "Allow" and "Condition" not in body
    assert _actions(stack, st) == ["dynamodb:BatchGetItem", "dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"]
    assert _resources(stack, st) == [_table(stack, "tables/vehicles")]


def test_grant_write_commands_exact_statement():
    stack, platform, fn = _setup()
    st = cms_platform.grant_write_commands(fn, platform)
    assert _actions(stack, st) == ["dynamodb:PutItem", "dynamodb:UpdateItem"]
    assert _resources(stack, st) == [_table(stack, "tables/commands")]
    assert "Condition" not in _json(stack, st)


def test_grant_read_lks_exact_statement():
    stack, platform, fn = _setup()
    st = cms_platform.grant_read_lks(fn, platform)
    assert _actions(stack, st) == ["dynamodb:BatchGetItem", "dynamodb:GetItem", "dynamodb:Query"]
    assert _resources(stack, st) == [_table(stack, "tables/lks-vehicle-state"), _table(stack, "tables/state-templates")]


def test_grants_attach_to_the_function_role():
    stack, platform, fn = _setup()
    cms_platform.grant_read_vehicles(fn, platform)
    template = App.of(stack).synth().get_stack_by_name(stack.stack_name).template
    policies = [r for r in template["Resources"].values() if r["Type"] == "AWS::IAM::Policy"]
    assert len(policies) == 1
    statements = policies[0]["Properties"]["PolicyDocument"]["Statement"]
    assert any("dynamodb:Scan" in s["Action"] for s in statements)


def test_table_arn_refuses_non_table_key():
    stack, platform, fn = _setup()
    with pytest.raises(cms_platform.PlatformContextError):
        grants_tables.table_arn(fn, platform, "api/url")
    with pytest.raises(cms_platform.PlatformContextError):
        grants_tables.table_arn(fn, platform, "tables/not-in-contract")


def test_grant_refuses_function_without_role():
    stack, platform, _ = _setup()

    class NoRole:
        role = None

    with pytest.raises(cms_platform.PlatformContextError):
        cms_platform.grant_read_vehicles(NoRole(), platform)


# IoT publish


def test_grant_publish_topic_exact_statement():
    stack, platform, fn = _setup()
    st = cms_platform.grant_publish_topic(fn, platform, "cms/fleetwise/vehicles/*/ota/offer")
    assert _actions(stack, st) == ["iot:Publish"]
    assert _resources(stack, st) == [
        f"arn:${{AWS::Partition}}:iot:{REGION}:{ACCOUNT}:topic/cms/fleetwise/vehicles/*/ota/offer"]


@pytest.mark.parametrize("pattern", [
    "*", "*/x", "c*/x", "$aws/things/x/shadow/update", "$aws", "/cms/x", "", None,
    # first two segments must be literal; * only as a whole segment; never a trailing * or #
    "cms/*", "vehicles/*", "cms/fleetwise/*", "cms/fleetwise/vehicles/*", "cms/fleet*/x", "cms/*/vehicles/x/y",
    "cms/fleetwise/vehicles/x*/ota/offer", "cms/fleetwise/vehicles/#", "cms/fleetwise/vehicles/+/ota/offer",
    "cms/fleetwise/vehicles/?/ota/offer", "cms//vehicles/*/x", "cms/fleetwise/vehicles/*/ota/",
])
def test_grant_publish_topic_refuses_broad_or_reserved(pattern):
    stack, platform, fn = _setup()
    with pytest.raises(cms_platform.PlatformContextError):
        cms_platform.grant_publish_topic(fn, platform, pattern)


# EventBridge


def test_grant_put_platform_event_exact_statement():
    stack, platform, fn = _setup()
    st = cms_platform.grant_put_platform_event(fn, platform)
    body = _json(stack, st)
    assert _actions(stack, st) == ["events:PutEvents"]
    assert _resources(stack, st) == [f"arn:${{AWS::Partition}}:events:{REGION}:{ACCOUNT}:event-bus/default"]
    assert body["Condition"] == {"StringEquals": {
        "events:source": "platform.vehicle-attributes", "events:detail-type": "vehicle-attributes-changed"}}


def test_grant_put_platform_event_reads_the_contract():
    stack, platform, fn = _setup()
    platform.contract = copy.deepcopy(platform.contract)
    platform.contract["vehicleAttributes"]["changeEvent"] = {"source": "platform.other", "detailType": "x-changed"}
    body = _json(stack, cms_platform.grant_put_platform_event(fn, platform))
    assert body["Condition"] == {"StringEquals": {"events:source": "platform.other",
                                                  "events:detail-type": "x-changed"}}


@pytest.mark.parametrize("event", [None, {}, {"source": "*", "detailType": "x"}, {"source": "cms.*", "detailType": "x"},
                                   {"source": "cms.platform.x", "detailType": "*"}, {"source": "", "detailType": "x"},
                                   {"source": "cms.platform.x"}, {"source": 3, "detailType": "x"}])
def test_grant_put_platform_event_refuses_a_missing_or_wildcard_event(event):
    stack, platform, fn = _setup()
    platform.contract = copy.deepcopy(platform.contract)
    if event is None:
        del platform.contract["vehicleAttributes"]["changeEvent"]
    else:
        platform.contract["vehicleAttributes"]["changeEvent"] = event
    with pytest.raises(cms_platform.PlatformContextError):
        cms_platform.grant_put_platform_event(fn, platform)


def test_change_event_is_in_the_shipped_contract():
    assert cms_platform.vehicle_attributes_change_event(cms_platform.load_contract()) == (
        "platform.vehicle-attributes", "vehicle-attributes-changed")


# Vehicle attributes


def test_vehicle_attribute_names_default_and_owner():
    contract = cms_platform.load_contract()
    assert grants_tables.vehicle_attribute_names(contract) == DEFAULT_ATTRIBUTES
    assert grants_tables.vehicle_attribute_names(contract, include_owner_attributes=True) == \
        sorted(DEFAULT_ATTRIBUTES + OWNER_ATTRIBUTES)


class _Probe(dict):
    """A row that records every top-level field read from it."""

    def __init__(self, seen, *args):
        super().__init__(*args)
        self.seen = seen

    def __contains__(self, key):
        self.seen.add(key)
        return super().__contains__(key)

    def __getitem__(self, key):
        self.seen.add(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self.seen.add(key)
        return super().get(key, default)


def test_vehicle_attribute_names_are_the_fields_resolve_reads():
    from cms_platform_runtime.vehicle_attributes import resolve

    contract = cms_platform.load_contract()
    section = contract["vehicleAttributes"]
    seen: set = set()
    # A trim on the car so the trimOverride path runs; every other field is absent, so each lookup is recorded.
    trim = next(s for s in section["attributes"] if s["name"] == "trim")["stored"]["field"]
    view = resolve(_Probe(seen, {trim: "LR"}), _Probe(seen), _Probe(seen), section)
    assert view["values"].get("trim") == "LR"
    # Derived from the catalogue: stored fields plus each trimOverride container, top level only.
    catalogue = {spec["stored"]["field"].split(".", 1)[0] for spec in [*section["attributes"], *section["families"]]}
    catalogue |= {spec["trimOverride"].split(".", 1)[0] for spec in section["attributes"] if spec.get("trimOverride")}
    assert seen == catalogue
    keys = set(grants_tables._ATTRIBUTE_JOIN_KEYS) | set(grants_tables._ATTRIBUTE_TABLE_KEYS)
    assert set(grants_tables.vehicle_attribute_names(contract, include_owner_attributes=True)) == seen | keys
    assert "trims" in grants_tables.vehicle_attribute_names(contract)


def test_owner_field_stays_out_even_when_shared():
    contract = cms_platform.load_contract()
    contract["vehicleAttributes"]["attributes"].append(
        {"name": "x", "stored": {"table": "vehicles", "field": "attributes.x"}, "personal": "no"})
    assert "attributes" not in grants_tables.vehicle_attribute_names(contract)


def test_vehicle_attribute_names_refuses_unknown_table():
    contract = cms_platform.load_contract()
    contract["vehicleAttributes"]["attributes"].append(
        {"name": "x", "stored": {"table": "elsewhere", "field": "x"}, "personal": "no"})
    with pytest.raises(cms_platform.PlatformContextError):
        grants_tables.vehicle_attribute_names(contract)


@pytest.mark.parametrize("owner", [False, True])
def test_grant_read_vehicle_attributes_exact_statement(owner):
    stack, platform, fn = _setup()
    platform.contract["vehicleAttributes"]["ownerAttributeReaders"] = [READER]
    st = cms_platform.grant_read_vehicle_attributes(fn, platform, include_owner_attributes=owner,
                                                    reader=READER if owner else None)
    body = _json(stack, st)
    assert _actions(stack, st) == ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"]
    assert _resources(stack, st) == [_table(stack, "tables/vehicles"), _table(stack, "tables/vehicle-models"),
                                     _table(stack, "tables/fleets")]
    expected = sorted(DEFAULT_ATTRIBUTES + OWNER_ATTRIBUTES) if owner else DEFAULT_ATTRIBUTES
    assert body["Condition"] == {
        "ForAllValues:StringEquals": {"dynamodb:Attributes": expected},
        "StringEqualsIfExists": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"},
        "Null": {"dynamodb:Attributes": "false"},
    }
    if not owner:
        for name in OWNER_ATTRIBUTES:
            assert name not in body["Condition"]["ForAllValues:StringEquals"]["dynamodb:Attributes"]


# No wildcard resources


def test_no_synthesized_resource_has_a_wildcard():
    stack, platform, fn = _setup()
    platform.contract["vehicleAttributes"]["ownerAttributeReaders"] = [READER]
    statements = [
        cms_platform.grant_read_vehicles(fn, platform),
        cms_platform.grant_write_commands(fn, platform),
        cms_platform.grant_read_lks(fn, platform),
        cms_platform.grant_put_platform_event(fn, platform),
        cms_platform.grant_read_vehicle_attributes(fn, platform),
        cms_platform.grant_read_vehicle_attributes(fn, platform, include_owner_attributes=True, reader=READER),
    ]
    for st in statements:
        for resource in _resources(stack, st):
            assert "*" not in resource, resource
            assert "/index/" not in resource, resource


def _resource_nodes(tree: ast.AST):
    """AST subtrees that build an IAM resource: ``resources=``/``resource=``/``resource_name=`` keyword values and
    ``"Resource"`` dict values."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg in ("resources", "resource", "resource_name"):
                    yield kw.value
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "Resource":
                    yield value


def test_source_scan_no_resource_string_has_a_wildcard():
    """No file in ``cms_platform/`` builds a resource string containing ``*``. There is no documented ``/index/*``
    exception today: the helpers read base tables only (grants_tables module docstring)."""
    files = sorted(PACKAGE.rglob("*.py"))
    assert PACKAGE / "grants_tables.py" in files
    found = 0
    for path in files:
        for subtree in _resource_nodes(ast.parse(path.read_text())):
            found += 1
            for node in ast.walk(subtree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    assert "*" not in node.value, f"{path.name}:{node.lineno}: {node.value!r}"
    assert found >= 8  # the scan reaches the helpers, not an empty set


# Owner attributes: only a listed reader (spec D12)


def test_shipped_contract_lists_no_owner_attribute_reader():
    # Adding a reader is a review decision (v0.7.0: the segments evaluator); until then no role may hold the grant.
    assert cms_platform.load_contract()["vehicleAttributes"]["ownerAttributeReaders"] == []


@pytest.mark.parametrize("reader", [None, "", "sdv/segments-evaluator", "fleet/api"])
def test_owner_attributes_refused_without_a_listed_reader(reader):
    stack, platform, fn = _setup()
    before = len(fn.role.node.find_all())
    with pytest.raises(cms_platform.PlatformContextError, match="ownerAttributeReaders"):
        cms_platform.grant_read_vehicle_attributes(fn, platform, include_owner_attributes=True, reader=reader)
    assert len(fn.role.node.find_all()) == before  # nothing attached


def test_owner_attributes_refused_for_a_reader_listed_under_an_unknown_module():
    stack, platform, fn = _setup()
    platform.contract["vehicleAttributes"]["ownerAttributeReaders"] = ["nomodule/x"]
    with pytest.raises(cms_platform.PlatformContextError, match="unknown module"):
        cms_platform.grant_read_vehicle_attributes(fn, platform, include_owner_attributes=True, reader="nomodule/x")


def test_listed_reader_gets_owner_fields_and_another_reader_does_not():
    stack, platform, fn = _setup()
    platform.contract["vehicleAttributes"]["ownerAttributeReaders"] = [READER]
    st = cms_platform.grant_read_vehicle_attributes(fn, platform, include_owner_attributes=True, reader=READER)
    names = _json(stack, st)["Condition"]["ForAllValues:StringEquals"]["dynamodb:Attributes"]
    assert set(OWNER_ATTRIBUTES) <= set(names)
    with pytest.raises(cms_platform.PlatformContextError):
        cms_platform.grant_read_vehicle_attributes(fn, platform, include_owner_attributes=True, reader="sdv/other")


@pytest.mark.parametrize("reader", ["sdv/segments-evaluator ", " sdv/segments-evaluator", "SDV/segments-evaluator",
                                    "sdv/segments", "sdv/", "sdv", "sdv/segments-evaluator/x", 7,
                                    ["sdv/segments-evaluator"]])
def test_owner_attribute_reader_must_match_exactly(reader):
    stack, platform, fn = _setup()
    platform.contract["vehicleAttributes"]["ownerAttributeReaders"] = [READER]
    with pytest.raises(cms_platform.PlatformContextError, match="ownerAttributeReaders"):
        cms_platform.grant_read_vehicle_attributes(fn, platform, include_owner_attributes=True, reader=reader)


def test_owner_attribute_reader_list_must_be_a_list():
    stack, platform, fn = _setup()
    platform.contract["vehicleAttributes"]["ownerAttributeReaders"] = READER  # a string: `in` would match substrings
    with pytest.raises(cms_platform.PlatformContextError, match="must be a list"):
        cms_platform.grant_read_vehicle_attributes(fn, platform, include_owner_attributes=True, reader="sdv/segments")

