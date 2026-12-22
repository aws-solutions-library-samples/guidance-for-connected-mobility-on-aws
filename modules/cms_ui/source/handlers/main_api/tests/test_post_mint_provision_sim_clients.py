# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``post_mint_provision(..., sim_clients=...)`` attaches CMS-Vehicle-IoT-Policy-Sim
only when the caller says CMS stores the key for a simulator.

Issue: issues/2026-12-17-device-policy-sim-client-ids-any-cert (§ Fix design).

Run::

    cd modules/cms_ui/source/handlers/main_api
    python3 -m pytest tests/test_post_mint_provision_sim_clients.py -v
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock

import pytest

_HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _HANDLER_DIR)

import iot_device_policy as idp  # noqa: E402

_VIN = "1MRDNTEST00000042"
_VID = "VEH-SIM-42"
_CERT = "arn:aws:iot:us-west-2:000000000000:cert/abc"
_TYPE = "MERIDIAN-AZIMUTH"


class _AlreadyExists(Exception):
    pass


def _client(*, existing_policies: dict | None = None) -> MagicMock:
    """A MagicMock IoT client whose list/describe calls return terminating shapes.

    ``existing_policies`` maps policy name to the live default document; a
    ``create_policy`` for one of them raises ResourceAlreadyExistsException.
    """
    existing_policies = existing_policies or {}
    c = MagicMock()
    c.exceptions.ResourceAlreadyExistsException = _AlreadyExists
    c.describe_thing_type.return_value = {
        "thingTypeProperties": {"searchableAttributes": ["vehicleId"]},
        "thingTypeMetadata": {"deprecated": False},
    }
    c.list_things.return_value = {"things": [{"thingName": _VIN}]}

    def create_policy(policyName, policyDocument):
        if policyName in existing_policies:
            raise _AlreadyExists(policyName)
        return {}

    c.create_policy.side_effect = create_policy
    c.get_policy.side_effect = lambda policyName: {
        "policyDocument": json.dumps(existing_policies[policyName])
    }
    c.list_policy_versions.return_value = {"policyVersions": []}
    return c


def _attached(c: MagicMock) -> list[tuple[str, str]]:
    return [(k["policyName"], k["principal"]) for _, k in c.attach_principal_policy.call_args_list]


def _provision(c, sim_clients):
    idp.post_mint_provision(c, "staging", _VIN, _VID, _CERT, thing_type_name=_TYPE,
                            sim_clients=sim_clients)


def test_sim_clients_is_required_keyword_only():
    c = _client()
    with pytest.raises(TypeError):
        idp.post_mint_provision(c, "staging", _VIN, _VID, _CERT, thing_type_name=_TYPE)
    with pytest.raises(TypeError):
        idp.post_mint_provision(c, "staging", _VIN, _VID, _CERT, True, thing_type_name=_TYPE)
    c.create_thing.assert_not_called()
    c.attach_principal_policy.assert_not_called()


def test_sim_clients_true_attaches_scoped_then_sim():
    c = _client()
    _provision(c, True)
    assert _attached(c) == [(idp.SCOPED_POLICY_NAME, _CERT), (idp.SIM_POLICY_NAME, _CERT)]
    created = {k["policyName"]: json.loads(k["policyDocument"]) for _, k in c.create_policy.call_args_list}
    assert created == {
        idp.SCOPED_POLICY_NAME: idp.render_device_policy("staging"),
        idp.SIM_POLICY_NAME: idp.render_sim_policy("staging"),
    }


def test_sim_clients_false_attaches_only_scoped_and_never_touches_the_sim_policy():
    c = _client()
    _provision(c, False)
    assert _attached(c) == [(idp.SCOPED_POLICY_NAME, _CERT)]
    names = {k.get("policyName") for _, k in c.create_policy.call_args_list}
    names |= {k.get("policyName") for _, k in c.create_policy_version.call_args_list}
    names |= {k.get("policyName") for _, k in c.get_policy.call_args_list}
    assert idp.SIM_POLICY_NAME not in names, names


@pytest.mark.parametrize("bad", [0, None, "", []])
def test_falsy_non_bool_sim_clients_attaches_only_scoped(bad):
    c = _client()
    _provision(c, bad)
    assert _attached(c) == [(idp.SCOPED_POLICY_NAME, _CERT)]


def test_sim_policy_drift_publishes_the_sim_document():
    """A live sim policy with an older document gets a new default version (the
    shared ensure-current helper), and the scoped policy is left alone when current."""
    c = _client(existing_policies={
        idp.SCOPED_POLICY_NAME: idp.render_device_policy("staging"),
        idp.SIM_POLICY_NAME: {"Version": "2012-10-17", "Statement": []},
    })
    _provision(c, True)
    versions = [(k["policyName"], json.loads(k["policyDocument"]), k["setAsDefault"])
                for _, k in c.create_policy_version.call_args_list]
    assert versions == [(idp.SIM_POLICY_NAME, idp.render_sim_policy("staging"), True)]


def test_ensure_policy_current_trims_the_oldest_non_default_at_five():
    c = _client(existing_policies={"P": {"old": True}})
    c.list_policy_versions.return_value = {"policyVersions": [
        {"versionId": "5", "isDefaultVersion": True, "createDate": 5},
        {"versionId": "2", "isDefaultVersion": False, "createDate": 2},
        {"versionId": "1", "isDefaultVersion": False, "createDate": 1},
        {"versionId": "3", "isDefaultVersion": False, "createDate": 3},
        {"versionId": "4", "isDefaultVersion": False, "createDate": 4},
    ]}
    idp.ensure_policy_current(c, "P", {"new": True})
    assert [k["policyVersionId"] for _, k in c.delete_policy_version.call_args_list] == ["1"]
    c.create_policy_version.assert_called_once_with(
        policyName="P", policyDocument=json.dumps({"new": True}), setAsDefault=True)
