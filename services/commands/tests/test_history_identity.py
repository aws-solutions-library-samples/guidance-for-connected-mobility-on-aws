"""GET /api/commands/{vehicleId} returns an issuer role, never an identity.

Issue 2026-11-12-console-api-identity-fields: ``_get_history`` returned each commands-table row as
stored, so ``issuedBy`` and ``attestation.user_email`` (a person's email, or a script principal)
reached every fleet user, DMS technician and console session reading the car's commands. The
stored response can echo the attestation per component too. ``history_view`` drops every identity
key at any depth and adds ``issuedByRole``; the stored row is untouched.
"""
import copy
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from tests.test_get_history_sort import (  # noqa: F401  (fixture)
    _COMMANDS_TABLE,
    _REGION,
    _get_event,
    commands_lambda_with_gsi,
)

import history_view  # noqa: E402

PERSON = "pat.lee@example.com"
SCRIPT = "jdoe-iam+run_routine@script.cms.internal"

_CLEAR_ROW = {
    "commandId": "cmd-clear-1",
    "vehicleId": "VEH-TEST-001",
    "type": "sovd",
    "commandType": "clear_dtcs",
    "status": "SUCCEEDED",
    "timestamp": 3000,
    "issuedBy": PERSON,
    "attestation": {"text": "Brake pads replaced", "user_email": PERSON, "timestamp_ms": 2999},
    "response": {
        "verdict": "ok",
        "component_results": {
            "ECU_BRAKE": {"id": "ECU_BRAKE", "status": "CLEARED",
                          "attestation": {"text": "Brake pads replaced", "user_email": PERSON}},
        },
        "results": [{"attestation": {"user_email": PERSON}, "issued_by": PERSON}],
        # No writer stores these on a commands row today; pinned so a future one can't leak
        # through (review cycle 1 suggestion).
        "revocations": [{"ecu": "ECU2", "cleared_by": PERSON, "clearedBy": PERSON}],
    },
}


class TestIssuerRole:
    @pytest.mark.parametrize("who,role", [
        (PERSON, "operator"),
        ("operator", "operator"),
        (SCRIPT, "script"),
        ("avx-quality-agent", "script"),
        ("  Pat.Lee@Example.com ", "operator"),
        # Padded values whose role depends on stripping (review cycle 2 suggestion).
        (" operator ", "operator"),
        (" x@script.cms.internal ", "script"),
    ])
    def test_role(self, who, role):
        assert history_view.issuer_role(who) == role

    @pytest.mark.parametrize("missing", [None, "", "   ", 7])
    def test_missing_is_none(self, missing):
        assert history_view.issuer_role(missing) is None

    def test_matches_main_api_rule(self):
        """One rule for "who did it" across CMS responses (main_api fault_state_view)."""
        path = (Path(__file__).resolve().parents[3]
                / "modules/cms_ui/source/handlers/main_api/fault_state_view.py")
        spec = importlib.util.spec_from_file_location("p464_fault_state_view", path)
        fsv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fsv)
        for who in (PERSON, "operator", SCRIPT, "avx-quality-agent", "", None, "OPERATOR",
                    "x@script.cms.internal", "a@b", " operator ", " x@script.cms.internal ",
                    f"  {PERSON}  "):
            assert history_view.issuer_role(who) == fsv.fault_setter_role(who), who


class TestPublicCommandRow:
    def test_drops_identity_at_every_depth_and_keeps_the_rest(self):
        row = copy.deepcopy(_CLEAR_ROW)
        public = history_view.public_command_row(row)
        assert row == _CLEAR_ROW, "the stored row must not be mutated"
        text = json.dumps(public)
        assert PERSON not in text
        for key in ("issuedBy", "issued_by", "user_email", "clearedBy", "cleared_by"):
            assert f'"{key}"' not in text, key
        assert public["issuedByRole"] == "operator"
        assert public["attestation"] == {"text": "Brake pads replaced", "timestamp_ms": 2999}
        assert public["response"]["component_results"]["ECU_BRAKE"] == {
            "id": "ECU_BRAKE", "status": "CLEARED", "attestation": {"text": "Brake pads replaced"}}
        assert public["response"]["results"] == [{"attestation": {}}]
        assert public["response"]["revocations"] == [{"ecu": "ECU2"}]
        for key in ("commandId", "commandType", "status", "timestamp", "type", "vehicleId"):
            assert public[key] == _CLEAR_ROW[key]

    def test_driver_row_keeps_driver_id_and_gets_no_role(self):
        row = {"commandId": "c2", "vehicleId": "V", "issuedByDriverId": "DRV-1", "commandName": "lock"}
        assert history_view.public_command_row(row) == row

    def test_non_dict_passes_through(self):
        assert history_view.public_command_row(None) is None


class TestHistoryRoute:
    def test_history_response_has_roles_and_no_identity(self, commands_lambda_with_gsi):
        import boto3
        from decimal import Decimal

        table = boto3.resource("dynamodb", region_name=_REGION).Table(_COMMANDS_TABLE)
        table.put_item(Item=json.loads(json.dumps(_CLEAR_ROW), parse_float=Decimal))
        table.put_item(Item={"commandId": "cmd-read-1", "vehicleId": "VEH-TEST-001", "type": "sovd",
                             "commandType": "read_dtcs", "status": "SUCCEEDED", "timestamp": 2000,
                             "issuedBy": SCRIPT})
        resp = commands_lambda_with_gsi.handler(_get_event("VEH-TEST-001", {"limit": "10"}), None)
        assert resp["statusCode"] == 200, resp["body"]
        body = resp["body"]
        for leak in (PERSON, "jdoe-iam", "script.cms.internal", '"issuedBy"', '"user_email"'):
            assert leak not in body, leak
        rows = {r["commandId"]: r for r in json.loads(body)["commands"]}
        assert rows["cmd-clear-1"]["issuedByRole"] == "operator"
        assert rows["cmd-read-1"]["issuedByRole"] == "script"
        assert rows["cmd-clear-1"]["attestation"]["text"] == "Brake pads replaced"
        # The table keeps the audit record.
        stored = table.get_item(Key={"commandId": "cmd-clear-1"})["Item"]
        assert stored["issuedBy"] == PERSON
        assert stored["attestation"]["user_email"] == PERSON
