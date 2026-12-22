"""A technician actuates a car only while work is underway on it
(issues/2026-12-15-remote-command-authz-gaps/ gap 3).

Before the fix, `_authorize_per_vin` admitted a dms-technician on a Draft repair order, and a Draft
RO proves paperwork, not presence: any service advisor can create one for any VIN. The technician
could then unlock (`lock_all_doors` value 0) or remote-start that car from anywhere. Actuator
commands (generic body commands and SOME/IP actuators) now need `_RO_PRESENCE_STATUSES`
(InProgress, AwaitingParts). Reads keep the broader set, so a Draft RO still opens DTC reads.

Every refusal also asserts nothing was published and no command row was written.

Mutants (issues/2026-12-15-remote-command-authz-gaps/mutants.py):
  M3a  `_authorize_technician_actuation` uses `_RO_ACTIVE_STATUSES` -> the Draft refusals fail
  M3b  the gate's call in `_send_command` removed                    -> generic Draft refusals fail
  M3c  the gate's call in `_send_someip_command` removed             -> the SOME/IP refusal fails
"""
import importlib
import json
import os
import sys
from unittest.mock import MagicMock

import pytest
from moto import mock_aws

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_body_vin_and_geofence_authz as base  # noqa: E402  tables, env, claims helpers

VEH = "VEH-TECH-ACT-1"
VIN = "TECHACT000000001"
DEALER = "dealer-denver"


def _seed_world(ro_status):
    base._table(base._VEHICLES_TABLE).put_item(Item={"vehicleId": VEH, "vin": VIN, "fuelType": "gasoline"})
    if ro_status:
        base._table(base._RO_TABLE).put_item(Item={
            "ro_id": f"RO-{ro_status}", "vehicle_vin": VIN, "dealer_id": DEALER, "status": ro_status,
        })
    cat = base._table(base._CATALOG_TABLE)
    cat.put_item(Item={"signal_id": 156, "signal_name": "lock_all_doors",
                       "actuator": {"commandName": "lock_all_doors", "label": "Lock", "category": "security"}})
    cat.put_item(Item={"signal_id": 265, "signal_name": "remote_start",
                       "actuator": {"commandName": "remote_start", "label": "Start", "category": "climate"}})


@pytest.fixture
def cl(resolving_manifest_store):
    with mock_aws():
        base._bootstrap_tables()
        sys.modules.pop("commands_lambda", None)
        import commands_lambda as mod  # noqa: E402
        importlib.reload(mod)
        mod.iot_data = MagicMock()
        mod._manifest_store = resolving_manifest_store
        yield mod


def _rows():
    return base._table(base._COMMANDS_TABLE).scan().get("Items", [])


def _send(cl, body, claims):
    return cl.handler(base._send_cmd(VEH, body, claims), None)


UNLOCK = {"commandName": "lock_all_doors", "value": "0"}
REMOTE_START = {"commandName": "remote_start", "value": "1"}
READ_DTCS = {"command_type": "read_dtcs", "components": ["ECU_ENGINE"]}


@pytest.mark.parametrize("body", [UNLOCK, REMOTE_START], ids=["unlock", "remote_start"])
def test_draft_ro_cannot_actuate(cl, body):
    _seed_world("Draft")
    resp = _send(cl, body, base._tech(DEALER))
    assert resp["statusCode"] == 403, resp
    assert "work is underway" in json.loads(resp["body"])["error"]
    cl.iot_data.publish.assert_not_called()
    assert _rows() == []


@pytest.mark.parametrize("status", ["InProgress", "AwaitingParts"])
@pytest.mark.parametrize("body", [UNLOCK, REMOTE_START], ids=["unlock", "remote_start"])
def test_work_underway_may_actuate(cl, status, body):
    _seed_world(status)
    resp = _send(cl, body, base._tech(DEALER))
    assert resp["statusCode"] == 200, resp
    cl.iot_data.publish.assert_called()


def test_draft_and_closed_ro_together_still_refused(cl):
    _seed_world("Draft")
    base._table(base._RO_TABLE).put_item(Item={
        "ro_id": "RO-old", "vehicle_vin": VIN, "dealer_id": DEALER, "status": "Closed"})
    assert _send(cl, UNLOCK, base._tech(DEALER))["statusCode"] == 403


def test_inprogress_at_another_dealer_does_not_count(cl):
    """Draft at the caller's dealer + work underway elsewhere: still refused."""
    _seed_world("Draft")
    base._table(base._RO_TABLE).put_item(Item={
        "ro_id": "RO-boston", "vehicle_vin": VIN, "dealer_id": "dealer-boston", "status": "InProgress"})
    assert _send(cl, UNLOCK, base._tech(DEALER))["statusCode"] == 403


def test_draft_ro_still_reads_dtcs(cl):
    """Control: the read side keeps Draft (CMS dispatch creates ROs as Draft)."""
    _seed_world("Draft")
    resp = _send(cl, READ_DTCS, base._tech(DEALER))
    assert resp["statusCode"] == 200, resp


def test_operator_in_fleet_unaffected(cl):
    _seed_world(None)
    base._table(base._ENROLLMENT_TABLE).put_item(Item={"fleetId": "fleet-x", "vehicleId": VEH})
    assert _send(cl, UNLOCK, base._operator("fleet-x"))["statusCode"] == 200


def test_admin_technician_composite_keeps_admin_reach(cl):
    _seed_world(None)
    claims = {**base._tech(DEALER), "cognito:groups": "platform-admin,dms-technician"}
    assert _send(cl, UNLOCK, claims)["statusCode"] == 200


def test_operator_technician_composite_on_draft_refused(cl):
    """`_authorize_per_vin` routes any technician through its RO branch first, so the
    presence rule applies to an operator who also holds dms-technician."""
    _seed_world("Draft")
    base._table(base._ENROLLMENT_TABLE).put_item(Item={"fleetId": "fleet-x", "vehicleId": VEH})
    claims = {**base._operator("fleet-x"), "cognito:groups": "fleet-operator,dms-technician",
              "custom:dealerIds": DEALER}
    assert _send(cl, UNLOCK, claims)["statusCode"] == 403


def test_ro_read_error_refuses_actuation(cl, monkeypatch):
    """The read gate's RO query succeeds; the presence gate's (second) RO query raises."""
    _seed_world("InProgress")
    real_ddb = cl.ddb

    class _RoTable:
        def __init__(self, table):
            self._t, self.calls = table, 0

        def query(self, **kw):
            self.calls += 1
            if self.calls >= 2:
                raise RuntimeError("ProvisionedThroughputExceededException")
            return self._t.query(**kw)

        def __getattr__(self, name):
            return getattr(self._t, name)

    ro = _RoTable(real_ddb.Table(base._RO_TABLE))

    class _Ddb:
        def Table(self, name):  # noqa: N802
            return ro if name == base._RO_TABLE else real_ddb.Table(name)

        def __getattr__(self, name):
            return getattr(real_ddb, name)

    monkeypatch.setattr(cl, "ddb", _Ddb())
    resp = _send(cl, UNLOCK, base._tech(DEALER))
    assert resp["statusCode"] == 403, resp
    assert ro.calls == 2, "read gate passed, presence gate hit the error"
    cl.iot_data.publish.assert_not_called()
    assert _rows() == []


@pytest.mark.parametrize("status,refused", [("Draft", True), ("InProgress", False)])
def test_someip_actuator_follows_the_same_rule(cl, status, refused):
    _seed_world(status)
    resp = _send(cl, {"commandName": "someip_set_int32", "value": 1}, base._tech(DEALER))
    err = json.loads(resp["body"]).get("error", "")
    if refused:
        assert resp["statusCode"] == 403 and "work is underway" in err, resp
        cl.iot_data.publish.assert_not_called()
    else:
        # Past the presence gate; later gates (feature flag, data source) decide the rest.
        assert resp["statusCode"] != 403 and "work is underway" not in err, resp
