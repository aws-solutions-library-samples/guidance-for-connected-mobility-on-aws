"""S12 refusal tests: main_api attach and status paths refuse ``cms-critical-*`` campaigns (any case).

Spec ``2026-12-10-critical-events-stage-2`` S12, review ``review-g6-t62-t63-cycle2.md`` W1: only the
critical-event compiler's role writes, attaches or changes ``cms-critical-*`` campaign rows. These main_api routes
must refuse them, before any write:

* ``POST /api/v1/fleet-campaigns/assign``: the request ``campaignName``, then every matched template's
  ``campaignId`` and ``campaignName``.
* ``POST /api/v1/vehicles`` with ``campaignTemplateRef``: the ref, then the loaded template's
  ``campaignId`` and ``campaignName``. The vehicle create is refused entirely (400), as for a missing ref.
* ``POST /api/v1/fleet-campaigns/status`` (security review g6 T6.2/T6.3 cycle 1 W1): the request ``campaignId``
  before any read, then the stored row's ``campaignId``/``campaignName`` (read for every status) and every child
  row's, for platform-admin too. ``status`` must be RUNNING, SUSPENDED or STOPPED.

The prefix and message are copies of ``services/data_processing/lambda/campaign_names.py``; the parity
tests below read that file.

Mutants (each caught, files restored):
  M-ASSIGN-REQ    drop the assign request-name check: the request tests fail (query is called).
  M-ASSIGN-ROW    drop the assign template check: the stored-row tests fail (200 and writes).
  M-CREATE-REF    drop the create ref check: the ref tests fail (get_item is called).
  M-CREATE-ROW    drop the create loaded-row check: the stored-row tests fail (201 and writes).
  M-CASE          match case-sensitively: the mixed-case tests fail.
  M-STATUS-REQ    drop the status request-ID check: the request-ID tests fail (get_item/query are called).
  M-STATUS-ROW    check the stored row only for RUNNING: the STOPPED/SUSPENDED stored-row tests fail (200).
  M-STATUS-CHILD  drop the child rows from the status check: the child tests fail (200 and writes).
  M-STATUS-VALUE  drop the status allowlist: the unknown-status tests fail (200).

Run from modules/cms_ui/source/handlers/main_api/:
  python3 -m pytest -q test_fleet_campaigns_critical_refusal.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import sys
from unittest.mock import MagicMock, patch

import pytest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("REDIS_ENDPOINT", "")
os.environ.setdefault("VEHICLES_TABLE_NAME", "cms-test-storage-vehicles")
os.environ.setdefault("MAINTENANCE_ALERTS_TABLE_NAME", "cms-test-storage-maintenance-alerts")
os.environ.setdefault("SAFETY_EVENTS_TABLE_NAME", "cms-test-storage-safety-events")
os.environ.setdefault("FLEETS_TABLE_NAME", "cms-test-storage-fleets")
os.environ.setdefault("FLEET_ENROLLMENT_TABLE_NAME", "cms-test-storage-fleet-enrollment")
os.environ.setdefault("SERVICE_HISTORY_TABLE_NAME", "cms-test-storage-service-history")
os.environ.setdefault("DASHBOARD_METRICS_CACHE_TABLE", "cms-test-storage-dashboard-metrics-cache")
os.environ.setdefault("DRIVERS_TABLE_NAME", "cms-test-storage-drivers")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("MODEL_MANIFEST_TABLE_NAME", "cms-test-model-manifest")
os.environ.setdefault("CAMPAIGNS_TABLE_NAME", "cms-test-campaigns")

REPO_ROOT = pathlib.Path(SCRIPT_DIR).parents[4]
CAMPAIGN_NAMES_PY = REPO_ROOT / "services" / "data_processing" / "lambda" / "campaign_names.py"

FLEET_ID = "FLEET#ALPHA"
VALID_VIN = "1G1FY6S07N4100001"
OK_NAME = "cms-fleet-telemetry-basic"
CRITICAL_NAME = "cms-critical-stall"
MIXED_CASE_CRITICAL = ["CMS-Critical-stall", "Cms-CRITICAL-stall"]


@pytest.fixture
def index():
    sys.modules.pop("index", None)
    import index as mod
    return mod


def _campaign_names():
    spec = importlib.util.spec_from_file_location("_campaign_names_parity", CAMPAIGN_NAMES_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _claims() -> dict:
    return {"sub": "admin", "email": "admin@example.com", "cognito:groups": "platform-admin", "custom:tenantId": "test"}


def _template(campaign_id: str, campaign_name: str) -> dict:
    return {
        "campaignId": campaign_id,
        "campaignName": campaign_name,
        "targetArn": "template",
        "status": "ACTIVE",
        "owner": "oem",
        "collectionScheme": {},
        "signalsToCollect": [],
    }


# ── parity ───────────────────────────────────────────────────────────────────


def test_prefix_matches_campaign_names(index):
    assert index._CRITICAL_CAMPAIGN_PREFIX == _campaign_names().CRITICAL_CAMPAIGN_PREFIX


def test_refusal_message_matches_campaign_names(index):
    assert index._CRITICAL_REFUSAL == _campaign_names()._CRITICAL_REFUSAL


@pytest.mark.parametrize("name", [CRITICAL_NAME, *MIXED_CASE_CRITICAL, OK_NAME, "cms-criticalx", "", None, 7])
def test_helper_agrees_with_campaign_names(index, name):
    assert index._critical_name_error(name) == _campaign_names().critical_name_error(name)


# ── POST /api/v1/fleet-campaigns/assign ──────────────────────────────────────


def _assign(index, campaign_name: str, templates: list[dict]):
    camp_table = MagicMock()
    camp_table.query.return_value = {"Items": templates}
    camp_table.put_item.return_value = {}
    vehicles_table = MagicMock()
    vehicles_table.scan.return_value = {"Items": [{"vin": VALID_VIN, "vehicleId": VALID_VIN, "fleetId": FLEET_ID}]}

    def table(name):
        return vehicles_table if "vehicle" in (name or "").lower() else camp_table

    event = {
        "httpMethod": "POST",
        "path": "/api/v1/fleet-campaigns/assign",
        "queryStringParameters": None,
        "body": json.dumps({"fleetId": FLEET_ID, "campaignName": campaign_name}),
        "requestContext": {"authorizer": {"claims": _claims()}},
    }
    with patch.object(index, "dynamodb") as m:
        m.Table.side_effect = table
        m.meta.client.scan.return_value = {"Count": 0}
        resp = index.handler(event, None)
    return resp, camp_table, vehicles_table


def _assert_refused_nothing_written(index, resp, *tables):
    assert resp["statusCode"] == 400, resp.get("body")
    assert json.loads(resp["body"])["error"] == index._CRITICAL_REFUSAL
    for t in tables:
        t.put_item.assert_not_called()
        t.update_item.assert_not_called()
        t.batch_writer.assert_not_called()


@pytest.mark.parametrize("name", [CRITICAL_NAME, *MIXED_CASE_CRITICAL])
def test_assign_refuses_critical_request_name_before_the_read(index, name):
    resp, camp, veh = _assign(index, name, [_template(f"{OK_NAME}#1", OK_NAME)])
    _assert_refused_nothing_written(index, resp, camp, veh)
    camp.query.assert_not_called()


@pytest.mark.parametrize("stored_id,stored_name", [
    (f"{CRITICAL_NAME}#ref", OK_NAME),
    (f"{OK_NAME}#ref", CRITICAL_NAME),
    ("CMS-Critical-stall#ref", OK_NAME),
    (f"{OK_NAME}#ref", "Cms-CRITICAL-stall"),
])
def test_assign_refuses_template_whose_stored_id_or_name_is_critical(index, stored_id, stored_name):
    resp, camp, veh = _assign(index, OK_NAME, [_template(stored_id, stored_name)])
    _assert_refused_nothing_written(index, resp, camp, veh)


def test_assign_checks_every_matched_template_not_only_the_first(index):
    templates = [_template(f"{OK_NAME}#a", OK_NAME), _template(f"{CRITICAL_NAME}#b", OK_NAME)]
    resp, camp, veh = _assign(index, OK_NAME, templates)
    _assert_refused_nothing_written(index, resp, camp, veh)


def test_assign_control_non_critical_template_is_written(index):
    resp, camp, _veh = _assign(index, OK_NAME, [_template(f"{OK_NAME}#a", OK_NAME)])
    assert resp["statusCode"] == 200, resp.get("body")
    assert camp.put_item.called


# ── POST /api/v1/vehicles with campaignTemplateRef ───────────────────────────


def _create(index, ref: str, template_row: dict):
    vehicles_table = MagicMock()
    vehicles_table.get_item.return_value = {}
    vehicles_table.query.return_value = {"Items": []}
    vehicles_table.put_item.return_value = {}
    model_table = MagicMock()
    model_table.scan.return_value = {"Items": [{
        "modelManifestName": "CMS-Fleet-Default",
        "modelManifestVersion": "1",
        "status": "ACTIVE",
        "decoderManifestRef": "meridian-azimuth-v1",
    }]}
    campaigns_table = MagicMock()
    campaigns_table.get_item.return_value = {"Item": template_row}
    campaigns_table.put_item.return_value = {}

    def table(name):
        n = (name or "").lower()
        if "model" in n or "manifest" in n:
            return model_table
        if "campaign" in n:
            return campaigns_table
        return vehicles_table

    iot = MagicMock()
    iot.list_things.return_value = {"things": []}
    iot.create_keys_and_certificate.return_value = {
        "certificateArn": "arn:aws:iot:us-east-1:123456789012:cert/abc123",
        "certificateId": "abc123",
        "certificatePem": "-----BEGIN CERTIFICATE-----\nMOCK\n-----END CERTIFICATE-----\n",
        "keyPair": {"PublicKey": "MOCK_PUB", "PrivateKey": "MOCK_PRIV"},
    }
    event = {
        "httpMethod": "POST",
        "path": "/api/v1/vehicles",
        "queryStringParameters": None,
        "body": json.dumps({"entry": {
            "vin": VALID_VIN,
            "modelManifestName": "CMS-Fleet-Default",
            "producer": "cms-native",
            "campaignTemplateRef": ref,
        }}),
        "requestContext": {"authorizer": {"claims": _claims()}},
    }
    with patch.object(index, "dynamodb") as m:
        m.Table.side_effect = table
        m.meta.client.scan.return_value = {"Count": 0}
        with patch.object(index.boto3, "client", return_value=iot):
            resp = index.handler(event, None)
    return resp, vehicles_table, campaigns_table, iot


def _assert_create_refused(index, resp, vehicles_table, campaigns_table, iot):
    _assert_refused_nothing_written(index, resp, vehicles_table, campaigns_table)
    iot.create_thing.assert_not_called()
    iot.create_keys_and_certificate.assert_not_called()


@pytest.mark.parametrize("ref", [f"{CRITICAL_NAME}#ref", "CMS-Critical-stall#ref", "cms-CRITICAL-stall"])
def test_create_refuses_critical_ref_before_the_read(index, ref):
    resp, veh, camp, iot = _create(index, ref, _template(ref, CRITICAL_NAME))
    _assert_create_refused(index, resp, veh, camp, iot)
    camp.get_item.assert_not_called()


@pytest.mark.parametrize("stored_id,stored_name", [
    (f"{CRITICAL_NAME}#ref", OK_NAME),
    (f"{OK_NAME}#ref", CRITICAL_NAME),
    ("CMS-Critical-stall#ref", OK_NAME),
    (f"{OK_NAME}#ref", "Cms-CRITICAL-stall"),
])
def test_create_refuses_loaded_template_whose_id_or_name_is_critical(index, stored_id, stored_name):
    resp, veh, camp, iot = _create(index, f"{OK_NAME}#ref", _template(stored_id, stored_name))
    _assert_create_refused(index, resp, veh, camp, iot)


def test_create_control_non_critical_template_writes_vehicle_and_campaign(index):
    resp, veh, camp, _iot = _create(index, f"{OK_NAME}#ref", _template(f"{OK_NAME}#ref", OK_NAME))
    assert resp["statusCode"] == 201, resp.get("body")
    assert veh.put_item.called
    camp.put_item.assert_called_once()


# ── POST /api/v1/fleet-campaigns/status ──────────────────────────────────────
# Security review g6 T6.2/T6.3 cycle 1 W1: platform-admin could STOP or SUSPEND a cms-critical-* row here.

STATUS_PATH = "/api/v1/fleet-campaigns/status"
FLEET_CAMPAIGN_ID = f"{OK_NAME}-fleet:{FLEET_ID}"


def _status(index, campaign_id: str, new_status: str, stored_row: dict | None, children: list[dict]):
    camp_table = MagicMock()
    camp_table.get_item.return_value = {"Item": stored_row} if stored_row is not None else {}
    camp_table.query.return_value = {"Items": children}
    camp_table.update_item.return_value = {}
    event = {
        "httpMethod": "POST",
        "path": STATUS_PATH,
        "queryStringParameters": None,
        "body": json.dumps({"campaignId": campaign_id, "status": new_status}),
        "requestContext": {"authorizer": {"claims": _claims()}},
    }
    with patch.object(index, "dynamodb") as m:
        m.Table.return_value = camp_table
        m.meta.client.scan.return_value = {"Count": 0}
        resp = index.handler(event, None)
    return resp, camp_table


def _child(campaign_id: str, campaign_name: str) -> dict:
    return dict(_template(campaign_id, campaign_name), targetArn=f"vehicle:{VALID_VIN}", sourceFleetId=FLEET_ID)


@pytest.mark.parametrize("new_status", ["STOPPED", "SUSPENDED", "RUNNING"])
@pytest.mark.parametrize("campaign_id", [
    "cms-critical-crash_stopped#meridian-azimuth-v1",
    "CMS-Critical-crash_stopped#meridian-azimuth-v1",
    "cms-CRITICAL-stall-fleet:FLEET#ALPHA",
])
def test_status_refuses_critical_request_id_before_any_read(index, campaign_id, new_status):
    """Admin claims. Mutant M-STATUS-REQ (drop the request-ID check) fails here: the reads run and update_item is
    called with the critical key."""
    resp, camp = _status(index, campaign_id, new_status, _template(campaign_id, OK_NAME), [])
    _assert_refused_nothing_written(index, resp, camp)
    camp.query.assert_not_called()
    camp.get_item.assert_not_called()


@pytest.mark.parametrize("new_status", ["STOPPED", "SUSPENDED", "RUNNING"])
@pytest.mark.parametrize("stored_name", [CRITICAL_NAME, "Cms-CRITICAL-stall"])
def test_status_refuses_when_the_stored_row_name_is_critical(index, stored_name, new_status):
    """Mutant M-STATUS-ROW (stored row not checked, or read only for RUNNING) fails here."""
    resp, camp = _status(index, FLEET_CAMPAIGN_ID, new_status, _template(FLEET_CAMPAIGN_ID, stored_name), [])
    _assert_refused_nothing_written(index, resp, camp)


@pytest.mark.parametrize("new_status", ["STOPPED", "SUSPENDED"])
@pytest.mark.parametrize("child_id,child_name", [
    (f"{CRITICAL_NAME}-{VALID_VIN}", OK_NAME),
    (f"{OK_NAME}-{VALID_VIN}", CRITICAL_NAME),
    (f"CMS-Critical-stall-{VALID_VIN}", OK_NAME),
    (f"{OK_NAME}-{VALID_VIN}", "cms-Critical-stall"),
])
def test_status_refuses_when_any_child_row_is_critical(index, child_id, child_name, new_status):
    """Mutant M-STATUS-CHILD (children not checked) fails here: the fleet row and the children are written."""
    children = [_child(f"{OK_NAME}-A", OK_NAME), _child(child_id, child_name)]
    resp, camp = _status(index, FLEET_CAMPAIGN_ID, new_status, _template(FLEET_CAMPAIGN_ID, OK_NAME), children)
    _assert_refused_nothing_written(index, resp, camp)


@pytest.mark.parametrize("bad", ["ACTIVE", "running", "DELETED", "", 7, None, ["RUNNING"]])
def test_status_refuses_unknown_status_value(index, bad):
    """Mutant M-STATUS-VALUE (no status allowlist) fails here for the non-empty values."""
    resp, camp = _status(index, FLEET_CAMPAIGN_ID, bad, _template(FLEET_CAMPAIGN_ID, OK_NAME), [])
    assert resp["statusCode"] == 400, resp.get("body")
    camp.update_item.assert_not_called()


@pytest.mark.parametrize("new_status", ["STOPPED", "SUSPENDED", "RUNNING"])
def test_status_control_non_critical_rows_are_written(index, new_status):
    children = [_child(f"{OK_NAME}-A", OK_NAME), _child(f"{OK_NAME}-B", OK_NAME)]
    resp, camp = _status(index, FLEET_CAMPAIGN_ID, new_status, _template(FLEET_CAMPAIGN_ID, OK_NAME), children)
    assert resp["statusCode"] == 200, resp.get("body")
    assert camp.update_item.call_count == 3
    assert {c.kwargs["ExpressionAttributeValues"][":s"] for c in camp.update_item.call_args_list} == {new_status}
