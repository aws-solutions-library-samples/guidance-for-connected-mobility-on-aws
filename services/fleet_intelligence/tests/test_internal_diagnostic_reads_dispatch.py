"""index.handler dispatch of the maker diagnostic-reads routes (spec 2026-11-10-quality-agent-sovd-reads D1).

The module's own behaviour is in test_internal_diagnostic_reads.py; this file pins the wiring:
- both resources reach the module before the fleet gate, with the caller ARN from
  ``AVX_TIER2_ROLE_ARN`` (another AVX role's session is refused);
- an unset ``COMMANDS_TABLE_NAME`` answers 503 before anything else;
- the IoT client handed to dispatch is an ``iot-data`` client.

Mutants (run 2026-11-10; recorded in the spec's decisions.md):
- the dispatch reads AVX_SIM_OPERATOR_ROLE_ARN    -> test_tier2_session_reaches_dispatch, test_sim_operator_session_is_refused
- the results resource not dispatched              -> test_results_route_reaches_the_module
"""
from __future__ import annotations

import json
import os
import sys

import pytest

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

_ACCT = "123456789012"
_TIER2_ROLE = f"arn:aws:iam::{_ACCT}:role/vsa-staging-tier2-scheduler-us-west-2"
_TIER2_SESSION = f"arn:aws:sts::{_ACCT}:assumed-role/vsa-staging-tier2-scheduler-us-west-2/s1"
_SIM_OP_ROLE = f"arn:aws:iam::{_ACCT}:role/vsa-staging-avx-sim-operator-us-west-2"
_SIM_OP_SESSION = f"arn:aws:sts::{_ACCT}:assumed-role/vsa-staging-avx-sim-operator-us-west-2/s1"


@pytest.fixture
def wired(monkeypatch):
    from services.fleet_intelligence import index, internal_diagnostic_reads as mod

    monkeypatch.setenv("AVX_TIER2_ROLE_ARN", _TIER2_ROLE)
    monkeypatch.setenv("AVX_SIM_OPERATOR_ROLE_ARN", _SIM_OP_ROLE)
    monkeypatch.setenv("COMMANDS_TABLE_NAME", "cms-staging-storage-commands")
    monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
    calls: list = []

    def _dispatch(event, body, *, role_arn, tables, iot_client, now):
        calls.append(("dispatch", role_arn, tables, iot_client, now))
        if not mod.moves.is_internal_caller(event, role_arn):
            return {"statusCode": 403, "headers": {}, "body": json.dumps({"error": "Not authorized"})}
        return {"statusCode": 200, "headers": {}, "body": json.dumps({"chosen": []})}

    def _results(event, body, *, role_arn, tables):
        calls.append(("results", role_arn, tables))
        if not mod.moves.is_internal_caller(event, role_arn):
            return {"statusCode": 403, "headers": {}, "body": json.dumps({"error": "Not authorized"})}
        return {"statusCode": 200, "headers": {}, "body": json.dumps({"results": []})}

    monkeypatch.setattr(mod, "dispatch_reads", _dispatch)
    monkeypatch.setattr(mod, "read_results", _results)

    class _FakeBoto3:
        @staticmethod
        def client(name, *a, **kw):
            return ("client", name)

    monkeypatch.setitem(sys.modules, "boto3", _FakeBoto3)
    return index, mod, calls


def _event(resource, session):
    return {
        "httpMethod": "POST",
        "resource": resource,
        "requestContext": {"identity": {"userArn": session, "accountId": _ACCT}},
        "body": json.dumps({"investigation_id": "inv-1", "phase": "dtcs"}),
    }


def test_tier2_session_reaches_dispatch(wired):
    index, mod, calls = wired
    resp = index.handler(_event(mod.INTERNAL_DIAGNOSTIC_READS_RESOURCE, _TIER2_SESSION))
    assert resp["statusCode"] == 200, resp
    (kind, role_arn, tables, iot_client, now) = calls[-1]
    assert kind == "dispatch"
    assert role_arn == _TIER2_ROLE
    assert tables == {"vehicles": "cms-staging-storage-vehicles",
                      "commands": "cms-staging-storage-commands"}
    assert iot_client == ("client", "iot-data")
    assert now.tzinfo is not None


def test_sim_operator_session_is_refused(wired):
    index, mod, _ = wired
    resp = index.handler(_event(mod.INTERNAL_DIAGNOSTIC_READS_RESOURCE, _SIM_OP_SESSION))
    assert resp["statusCode"] == 403


def test_results_route_reaches_the_module(wired):
    index, mod, calls = wired
    resp = index.handler(_event(mod.INTERNAL_DIAGNOSTIC_RESULTS_RESOURCE, _TIER2_SESSION))
    assert resp["statusCode"] == 200, resp
    assert calls[-1][0] == "results" and calls[-1][1] == _TIER2_ROLE


def test_unset_commands_table_is_503(wired, monkeypatch):
    index, mod, calls = wired
    monkeypatch.delenv("COMMANDS_TABLE_NAME")
    resp = index.handler(_event(mod.INTERNAL_DIAGNOSTIC_READS_RESOURCE, _TIER2_SESSION))
    assert resp["statusCode"] == 503
    assert calls == []
