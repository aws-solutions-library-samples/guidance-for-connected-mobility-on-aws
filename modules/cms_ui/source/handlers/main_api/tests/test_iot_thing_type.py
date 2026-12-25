# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""SDV OTA v1a D4: model thing types (``iot_device_policy.ensure_thing_type``).

The credential-provider grant ``ota/artifacts/${credentials-iot:ThingTypeName}/*``
scopes a car to its model's artifacts, so every car thing carries a thing type named
by its ``modelManifestName``. The type must keep ``vehicleId`` searchable or the
uniqueness gate stops finding typed things.
"""
from __future__ import annotations

import os
import sys

import botocore.session
import pytest
from botocore.stub import Stubber

_HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _HANDLER_DIR)

import iot_device_policy as idp  # noqa: E402

_NAME = "MERIDIAN-AZIMUTH"
_ARN = f"arn:aws:iot:us-east-1:123456789012:thingtype/{_NAME}"


def _iot():
    client = botocore.session.get_session().create_client("iot", region_name="us-east-1")
    return client, Stubber(client)


def _describe(searchable, deprecated=False):
    return {
        "thingTypeName": _NAME,
        "thingTypeArn": _ARN,
        "thingTypeProperties": {"searchableAttributes": searchable},
        "thingTypeMetadata": {"deprecated": deprecated},
    }


@pytest.mark.parametrize("name", ["MERIDIAN-AZIMUTH", "M", "a_b-9", "X" * 64])
def test_valid_names_accepted(name):
    assert idp.validate_thing_type_name(name) == name


@pytest.mark.parametrize(
    "name", [None, "", "MERIDIAN.AZIMUTH", "M:A", "a/b", "-X", "_X", "X" * 65, "M A", 7]
)
def test_invalid_names_refused_before_any_iot_call(name):
    client, stubber = _iot()
    with stubber:  # no responses queued: any IoT call fails the test
        with pytest.raises(ValueError):
            idp.ensure_thing_type(client, name)
        stubber.assert_no_pending_responses()


def test_creates_the_type_with_vehicle_id_searchable():
    client, stubber = _iot()
    stubber.add_response(
        "create_thing_type",
        {"thingTypeName": _NAME, "thingTypeArn": _ARN},
        expected_params={
            "thingTypeName": _NAME,
            "thingTypeProperties": {
                "thingTypeDescription": f"Vehicle model {_NAME} (OTA artifact scope)",
                "searchableAttributes": ["vehicleId"],
            },
        },
    )
    stubber.add_response("describe_thing_type", _describe(["vehicleId"]),
                         expected_params={"thingTypeName": _NAME})
    with stubber:
        idp.ensure_thing_type(client, _NAME)
        stubber.assert_no_pending_responses()


def test_existing_usable_type_is_accepted():
    client, stubber = _iot()
    stubber.add_client_error("create_thing_type", "ResourceAlreadyExistsException")
    stubber.add_response("describe_thing_type", _describe(["color", "vehicleId"]))
    with stubber:
        idp.ensure_thing_type(client, _NAME)
        stubber.assert_no_pending_responses()


@pytest.mark.parametrize("already_exists", [True, False])
def test_type_without_vehicle_id_searchable_is_refused(already_exists):
    client, stubber = _iot()
    if already_exists:
        stubber.add_client_error("create_thing_type", "ResourceAlreadyExistsException")
    else:
        stubber.add_response("create_thing_type", {"thingTypeName": _NAME})
    stubber.add_response("describe_thing_type", _describe(["color"]))
    with stubber:
        with pytest.raises(RuntimeError, match="searchable"):
            idp.ensure_thing_type(client, _NAME)


def test_deprecated_type_is_refused():
    client, stubber = _iot()
    stubber.add_client_error("create_thing_type", "ResourceAlreadyExistsException")
    stubber.add_response("describe_thing_type", _describe(["vehicleId"], deprecated=True))
    with stubber:
        with pytest.raises(RuntimeError, match="deprecated"):
            idp.ensure_thing_type(client, _NAME)


def test_post_mint_provision_refuses_a_bad_type_before_any_iot_call():
    client, stubber = _iot()
    with stubber:
        with pytest.raises(ValueError):
            idp.post_mint_provision(client, "staging", "VIN0001", "VEH-1",
                                    "arn:aws:iot:r:a:cert/x", thing_type_name="MERIDIAN.AZIMUTH",
                                    sim_clients=True)


def test_post_mint_provision_requires_the_thing_type():
    client, _ = _iot()
    with pytest.raises(TypeError):
        idp.post_mint_provision(client, "staging", "VIN0001", "VEH-1", "arn:aws:iot:r:a:cert/x",
                                sim_clients=True)


def test_existing_thing_is_retyped_on_update():
    client, stubber = _iot()
    stubber.add_response("create_thing_type", {"thingTypeName": _NAME})
    stubber.add_response("describe_thing_type", _describe(["vehicleId"]))
    stubber.add_client_error("create_thing", "ResourceAlreadyExistsException",
                             expected_params={
                                 "thingName": "VIN0001", "thingTypeName": _NAME,
                                 "attributePayload": {"attributes": {"vehicleId": "VEH-1"}},
                             })
    stubber.add_response("update_thing", {}, expected_params={
        "thingName": "VIN0001", "thingTypeName": _NAME,
        "attributePayload": {"attributes": {"vehicleId": "VEH-1"}, "merge": True},
    })
    # Post-write re-check finds a conflict, so the sequence stops before any attach.
    stubber.add_response("list_things", {"things": [{"thingName": "VIN0001"},
                                                    {"thingName": "VIN0002"}]})
    stubber.add_response("update_thing", {})
    with stubber:
        with pytest.raises(ValueError, match="conflict"):
            idp.post_mint_provision(client, "staging", "VIN0001", "VEH-1",
                                    "arn:aws:iot:r:a:cert/x", thing_type_name=_NAME, sim_clients=True)
        stubber.assert_no_pending_responses()
