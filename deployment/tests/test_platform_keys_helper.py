# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``stacks._platform_keys.write_platform_keys``: a writer stack writes exactly its contract keys (G3 T1)."""
import sys
from pathlib import Path

import pytest

DEPLOYMENT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEPLOYMENT))

from aws_cdk import App, Fn, Stack  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks import _platform_keys as pk  # noqa: E402

CONTRACT = {
    "keys": [
        {"name": "auth/user-pool-id", "type": "String", "writer": "platform-auth", "interimWriter": "ui",
         "milestone": "M1"},
        {"name": "api/url", "type": "String", "writer": "ui", "milestone": "M3"},
        {"name": "msk/subnet-ids", "type": "StringList", "writer": "msk", "milestone": "M1"},
        {"name": "tables/vehicles", "type": "String", "writer": "storage", "milestone": "M1"},
    ],
    "synthTimeCoreKeys": [{"name": "mqtt/topic-schemes", "type": "StringList", "writer": "iot"}],
}


def _stack():
    return Stack(App(), "S")


def test_keys_for_writer_uses_interim_writer_and_reached_milestones_only():
    assert pk.keys_for_writer(CONTRACT, "ui") == {"auth/user-pool-id": "String"}
    assert pk.keys_for_writer(CONTRACT, "platform-auth") == {}
    assert pk.keys_for_writer(CONTRACT, "iot") == {"mqtt/topic-schemes": "StringList"}


def test_writes_named_parameters_with_contract_types():
    stack = _stack()
    pk.write_platform_keys(stack, "test", "msk", {"msk/subnet-ids": ["subnet-a", "subnet-b"]}, contract=CONTRACT)
    pk.write_platform_keys(stack, "test", "storage", {"tables/vehicles": "cms-test-storage-vehicles"},
                           contract=CONTRACT)
    t = Template.from_stack(stack)
    t.has_resource_properties("AWS::SSM::Parameter", {"Name": "/platform/test/msk/subnet-ids",
                                                      "Type": "StringList", "Value": "subnet-a,subnet-b"})
    t.has_resource_properties("AWS::SSM::Parameter", {"Name": "/platform/test/tables/vehicles",
                                                      "Type": "String", "Value": "cms-test-storage-vehicles"})


def test_a_missing_key_refuses():
    with pytest.raises(pk.PlatformKeyError, match="missing contract keys"):
        pk.write_platform_keys(_stack(), "test", "ui", {}, contract=CONTRACT)


def test_a_key_the_writer_does_not_own_refuses():
    with pytest.raises(pk.PlatformKeyError, match="doesn't own"):
        pk.write_platform_keys(_stack(), "test", "storage",
                               {"tables/vehicles": "t", "auth/user-pool-id": "p"}, contract=CONTRACT)


def test_a_writer_with_no_keys_refuses():
    with pytest.raises(pk.PlatformKeyError, match="assigns no reached key"):
        pk.write_platform_keys(_stack(), "test", "platform-auth", {}, contract=CONTRACT)


@pytest.mark.parametrize("value", ["", None, 3, ["x"]])
def test_a_bad_string_value_refuses(value):
    with pytest.raises(pk.PlatformKeyError):
        pk.write_platform_keys(_stack(), "test", "storage", {"tables/vehicles": value}, contract=CONTRACT)


@pytest.mark.parametrize("value", [[], ["a", ""], "a,b"])
def test_a_bad_string_list_value_refuses(value):
    with pytest.raises(pk.PlatformKeyError):
        pk.write_platform_keys(_stack(), "test", "msk", {"msk/subnet-ids": value}, contract=CONTRACT)


def test_a_string_list_accepts_a_joined_token():
    stack = _stack()
    token = Fn.join(",", Fn.split(",", Fn.import_value("x")))
    pk.write_platform_keys(stack, "test", "msk", {"msk/subnet-ids": token}, contract=CONTRACT)
    Template.from_stack(stack).resource_count_is("AWS::SSM::Parameter", 1)


@pytest.mark.parametrize("stage", ["Staging", "", "a/b", "x_y"])
def test_a_bad_stage_refuses(stage):
    with pytest.raises(pk.PlatformKeyError):
        pk.write_platform_keys(_stack(), stage, "storage", {"tables/vehicles": "t"}, contract=CONTRACT)


def test_the_real_contract_loads_and_every_m1_writer_has_keys():
    contract = pk.load_contract()
    for writer in ("ui", "storage", "msk", "data-processing", "lks", "flink", "ui-analytics", "simulation",
                   "commands", "fleetwise", "telemetry-integration", "iot"):
        assert pk.keys_for_writer(contract, writer), writer


def test_construct_ids_are_stable_and_unique_across_the_contract():
    contract = pk.load_contract()
    names = [k["name"] for k in contract["keys"]] + [k["name"] for k in contract["synthTimeCoreKeys"]]
    ids = [pk.construct_id(n) for n in names]
    assert len(set(ids)) == len(ids)
    assert pk.construct_id("auth/user-pool-id") == "PlatformKeyAuthUserPoolId"


def test_a_mirror_writes_the_other_writers_full_set_under_mirror_ids():
    stack = _stack()
    pk.write_platform_keys(stack, "test", "ui", {"tables/vehicles": "t"}, contract=CONTRACT, mirror_of="storage")
    resources = Template.from_stack(stack).find_resources("AWS::SSM::Parameter")
    assert [k for k in resources if k.startswith("PlatformKeyMirrorTablesVehicles")], list(resources)
    with pytest.raises(pk.PlatformKeyError, match="missing contract keys"):
        pk.write_platform_keys(_stack(), "test", "ui", {}, contract=CONTRACT, mirror_of="storage")
    with pytest.raises(pk.PlatformKeyError, match="mirror itself"):
        pk.write_platform_keys(_stack(), "test", "storage", {"tables/vehicles": "t"}, contract=CONTRACT,
                               mirror_of="storage")
