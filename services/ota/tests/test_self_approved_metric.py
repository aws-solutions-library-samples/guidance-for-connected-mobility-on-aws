# SPDX-License-Identifier: Apache-2.0
"""A self-approval prints one ``SelfApproved`` EMF line (security g7a c1 S1 / c3 S3, prompt 255 item 2).

OtaStack's ``<api fn>-self-approved`` alarm sums this metric; the alarm sends to ``cms-<stage>-ota-alarms``.

Mutations this file catches (prompt 255, recorded in the issue summary):
  M7  never print the EMF line                       -> test_self_approval_prints_one_emf_line
  M8  print it for every ok mutation                 -> test_other_approval_prints_no_emf_line
  (M9, the metric renamed on one side only, is caught in deployment/stacks/tests/test_ota_self_approved_alarm.py)

Run:
  cd deployment && .venv/bin/python -m pytest ../services/ota/tests/test_self_approved_metric.py -v
"""
from __future__ import annotations

import json

import services.ota.api as api
from services.ota import control
from services.ota.tests.fakes import OPERATOR_A, api_event
from services.ota.tests.test_platform_admin_d34 import ADMIN, PARAMS, _requested_campaign, self_ok  # noqa: F401

_ROUTE = f"{api.P}/campaigns/{{campaignId}}/start-approval"


def _emf_lines(out: str) -> list[dict]:
    lines = [json.loads(ln) for ln in out.splitlines() if ln.startswith("{")]
    return [ln for ln in lines if "_aws" in ln]


def test_self_approval_prints_one_emf_line(self_ok, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(api, "_deps", self_ok)
    _requested_campaign(self_ok)
    resp = api.handler(api_event("POST", _ROUTE, ADMIN, path_params=PARAMS), None)
    assert resp["statusCode"] == 200, resp
    (line,) = _emf_lines(capsys.readouterr().out)
    (directive,) = line["_aws"]["CloudWatchMetrics"]
    assert directive == {"Namespace": control.METRIC_NAMESPACE, "Dimensions": [[]],
                         "Metrics": [{"Name": api.SELF_APPROVED_METRIC, "Unit": "Count"}]}
    assert isinstance(line["_aws"]["Timestamp"], int)
    assert line[api.SELF_APPROVED_METRIC] == 1
    assert line["event"] == "ota_self_approved" and line["actor_sub"] == ADMIN.sub
    assert line["route"] == f"POST {_ROUTE}"


def test_other_approval_prints_no_emf_line(self_ok, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(api, "_deps", self_ok)
    _requested_campaign(self_ok, requester=OPERATOR_A)
    resp = api.handler(api_event("POST", _ROUTE, ADMIN, path_params=PARAMS), None)
    assert resp["statusCode"] == 200, resp
    assert _emf_lines(capsys.readouterr().out) == []


def test_refused_call_prints_no_emf_line(self_ok, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(api, "_deps", self_ok)
    resp = api.handler(api_event("POST", _ROUTE, ADMIN, path_params=PARAMS), None)  # no requested campaign
    assert resp["statusCode"] != 200
    assert _emf_lines(capsys.readouterr().out) == []

