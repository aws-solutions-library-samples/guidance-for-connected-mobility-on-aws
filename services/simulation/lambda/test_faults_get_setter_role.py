"""GET /faults names who set the faults as a role, never an identity.

Issue 2026-11-12-fleet-console-raw-labels: the fleet console's DTC section printed
``faultState.setBy``, which ``PUT /faults`` fills from the caller's email claim
(``<IAM user>+<script>@script.cms.internal`` for scripts, a person's email for console
users). The stored value stays as the audit record; the response carries
``setByRole`` (``script`` or ``operator``) instead.

Run:
    pytest services/simulation/lambda/test_faults_get_setter_role.py -v
"""
import copy
import json
import os
import sys
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("ECS_CLUSTER", "test-cluster")
os.environ.setdefault(
    "WORKER_TASK_DEF",
    "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1",
)
os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa,subnet-bbb")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-zzz")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")
os.environ.setdefault("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import simulation_lambda as sl  # noqa: E402

VEHICLE_ID = "VEH-SETTER-ROLE"
VIN = "1FWSETTERROLE0001"
SCRIPT_PRINCIPAL = "jdoe-iam+fc-cms-take-fault-set@script.cms.internal"
PERSON_EMAIL = "pat.lee@example.com"

BASE_FAULT_STATE = {
    "ecus": {"2": {"req": "0x7E1", "resp": "0x7E9", "dtcs": ["P0420"]}},
    "eventIds": ["maintenance.catalyst_efficiency_low"],
    "setAt": "2026-11-12T14:09:33+00:00",
    "requestId": "abcd1234",
}


def _stub(monkeypatch, fault_state):
    """Vehicles table holding ``fault_state``; campaign running; empty catalog."""
    item = {"vehicleId": VEHICLE_ID, "vin": VIN, "dataSource": "vehicle-telemetry"}
    if fault_state is not None:
        item["faultState"] = fault_state
    veh_tbl = MagicMock()
    veh_tbl.get_item.return_value = {"Item": item}
    camp_tbl = MagicMock()
    camp_tbl.query.return_value = {
        "Items": [{"campaignName": f"uds-dtc-polling-{VIN}", "status": "RUNNING"}]
    }
    event_tbl = MagicMock()
    event_tbl.scan.return_value = {"Items": []}

    def _table(name):
        if "event-catalog" in name:
            return event_tbl
        if "campaigns" in name:
            return camp_tbl
        return veh_tbl

    monkeypatch.setattr(sl.ddb, "Table", _table)
    return veh_tbl


def _get(monkeypatch, fault_state):
    veh_tbl = _stub(monkeypatch, fault_state)
    evt = {
        "httpMethod": "GET",
        "path": f"/api/simulation/vehicle/{VEHICLE_ID}/faults",
        "pathParameters": {"vehicleId": VEHICLE_ID},
        "requestContext": {"authorizer": {"claims": {
            "email": "viewer@example.com",
            "cognito:groups": "platform-admin",
        }}},
        "body": None,
        "queryStringParameters": None,
        "headers": {},
    }
    resp = sl._handle(evt)
    assert resp["statusCode"] == 200, resp
    return resp, json.loads(resp["body"]), veh_tbl


def test_script_principal_comes_back_as_script_role_with_no_identity(monkeypatch):
    stored = {**BASE_FAULT_STATE, "setBy": SCRIPT_PRINCIPAL}
    resp, body, _ = _get(monkeypatch, stored)
    fs = body["faultState"]
    assert "setBy" not in fs
    assert fs["setByRole"] == "script"
    assert "jdoe-iam" not in resp["body"]
    assert "script.cms.internal" not in resp["body"]


def test_person_email_comes_back_as_operator_role(monkeypatch):
    stored = {**BASE_FAULT_STATE, "setBy": PERSON_EMAIL}
    resp, body, _ = _get(monkeypatch, stored)
    assert body["faultState"]["setByRole"] == "operator"
    assert PERSON_EMAIL not in resp["body"]
    assert "pat.lee" not in resp["body"]


@pytest.mark.parametrize("bare", ["pattern-sample-online", "architect-enable-clear-button", "seed"])
def test_bare_script_name_comes_back_as_script_role(monkeypatch, bare):
    resp, body, _ = _get(monkeypatch, {**BASE_FAULT_STATE, "setBy": bare})
    assert body["faultState"]["setByRole"] == "script"
    assert bare not in resp["body"]


def test_upper_case_script_suffix_is_still_a_script(monkeypatch):
    stored = {**BASE_FAULT_STATE, "setBy": "JDoe+Seed@SCRIPT.CMS.INTERNAL"}
    _, body, _ = _get(monkeypatch, stored)
    assert body["faultState"]["setByRole"] == "script"


@pytest.mark.parametrize("missing", [None, "", "   "])
def test_no_setter_gives_no_role_key(monkeypatch, missing):
    stored = dict(BASE_FAULT_STATE)
    if missing is not None:
        stored["setBy"] = missing
    _, body, _ = _get(monkeypatch, stored)
    assert "setBy" not in body["faultState"]
    assert "setByRole" not in body["faultState"]


def test_other_fault_state_fields_come_back_unchanged(monkeypatch):
    stored = {**BASE_FAULT_STATE, "setBy": SCRIPT_PRINCIPAL}
    _, body, _ = _get(monkeypatch, stored)
    expected = {**BASE_FAULT_STATE, "setByRole": "script"}
    assert body["faultState"] == expected


def test_no_fault_state_stays_null(monkeypatch):
    _, body, _ = _get(monkeypatch, None)
    assert body["faultState"] is None


def test_get_does_not_touch_the_stored_row(monkeypatch):
    stored = {**BASE_FAULT_STATE, "setBy": SCRIPT_PRINCIPAL}
    before = copy.deepcopy(stored)
    _, _, veh_tbl = _get(monkeypatch, stored)
    assert stored == before, "the read must not mutate the item it got back"
    veh_tbl.update_item.assert_not_called()
    veh_tbl.put_item.assert_not_called()


def test_put_still_stores_the_callers_email_as_the_audit_record(monkeypatch):
    """The fix is in responses only: PUT keeps writing the caller's email to setBy."""
    veh_tbl = _stub(monkeypatch, None)
    event_tbl = MagicMock()
    event_tbl.get_item.return_value = {"Item": {
        "event_id": "maintenance.catalyst_efficiency_low", "dtc_code": "P0420",
    }}
    camp_tbl = MagicMock()
    camp_tbl.query.return_value = {
        "Items": [{"campaignName": f"uds-dtc-polling-{VIN}", "status": "RUNNING"}]
    }

    def _table(name):
        if "event-catalog" in name:
            return event_tbl
        if "campaigns" in name:
            return camp_tbl
        return veh_tbl

    monkeypatch.setattr(sl.ddb, "Table", _table)
    evt = {
        "httpMethod": "PUT",
        "path": f"/api/simulation/vehicle/{VEHICLE_ID}/faults",
        "pathParameters": {"vehicleId": VEHICLE_ID},
        "requestContext": {"authorizer": {"claims": {
            "email": SCRIPT_PRINCIPAL,
            "cognito:groups": "platform-admin",
        }}},
        "body": json.dumps({"maintenance_scenarios": ["maintenance.catalyst_efficiency_low"]}),
        "queryStringParameters": None,
        "headers": {},
    }
    resp = sl._handle(evt)
    assert resp["statusCode"] == 200, resp
    written = veh_tbl.update_item.call_args.kwargs["ExpressionAttributeValues"][":fs"]
    assert written["setBy"] == SCRIPT_PRINCIPAL
    assert "setByRole" not in written


def test_literal_operator_fallback_is_an_operator(monkeypatch):
    """``_caller`` stores the literal ``operator`` when a claim has no email or username."""
    _, body, _ = _get(monkeypatch, {**BASE_FAULT_STATE, "setBy": "operator"})
    assert body["faultState"]["setByRole"] == "operator"


# The same rule is copied into main_api (a separately deployed Lambda). Both copies
# must agree on every input (review cycle 1 suggestion).
_MAIN_API_VIEW = os.path.normpath(os.path.join(
    HERE, "..", "..", "..", "modules", "cms_ui", "source", "handlers", "main_api", "fault_state_view.py",
))

PARITY_CASES = [
    SCRIPT_PRINCIPAL, "X+Y@SCRIPT.CMS.INTERNAL", PERSON_EMAIL, "operator", "OPERATOR",
    "operator@force_event.py", "pattern-sample-online", "architect-enable-clear-button",
    "seed", "", "   ", None, 42, "a@b", "@script.cms.internal",
]


def test_main_api_copy_of_the_rule_agrees():
    assert os.path.exists(_MAIN_API_VIEW), (
        f"main_api's copy of the rule moved: {_MAIN_API_VIEW} (update this path, keep the check)"
    )
    import importlib.util

    spec = importlib.util.spec_from_file_location("p456_fault_state_view", _MAIN_API_VIEW)
    view = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(view)
    for case in PARITY_CASES:
        assert view.fault_setter_role(case) == sl._fault_setter_role(case), case
        fs = {**BASE_FAULT_STATE, "setBy": case}
        assert view.public_fault_state(fs) == sl._public_fault_state(fs), case
