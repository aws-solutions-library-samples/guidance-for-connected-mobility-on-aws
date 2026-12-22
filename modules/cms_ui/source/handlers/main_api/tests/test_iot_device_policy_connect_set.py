# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T2.3-A (spec 2026-12-10-one-cloud-connection-per-car, D10/D12/R13): pin the
``iot:Connect`` grants of ``render_device_policy`` and ``render_sim_policy``.

Since issues/2026-12-17-device-policy-sim-client-ids-any-cert the scoped policy
grants only ``client/<thing>`` and CMS-Vehicle-IoT-Policy-Sim grants
``client/<thing>-sim`` and ``client/<thing>-sim-*``. pre-P4 pin for the sim policy;
the P4 commit (T9.1) narrows it to {<thing>-sim-*} and keeps the other assertions.

Statements are selected by IAM-style matching (case-insensitive, wildcards on either
side), so a widened grant (``iot:*``, ``iot:Conn*``, ``*``) is seen as a Connect grant.
The one Connect statement's Condition (the cert-to-thing binding) is pinned exactly.

Mutants caught: re-adding a ``-sim`` resource to the scoped policy; dropping one from
the sim policy; replacing the resources with
``client/*``; adding an ``iot:*`` on ``*`` statement; removing the ``IsAttached``
condition (security review Group 2 cycle 1, Warning).

Run::

    cd modules/cms_ui/source/handlers/main_api
    python3 -m pytest tests/test_iot_device_policy_connect_set.py -v
"""
from __future__ import annotations

import fnmatch
import os
import sys

_HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _HANDLER_DIR)

from iot_device_policy import render_device_policy, render_sim_policy  # noqa: E402

# Built independently of the module's private constants.
_THING = "${iot:Connection.Thing.ThingName}"
_CLIENT = "arn:aws:iot:*:*:client/"
_EXPECTED_CONNECT = {_CLIENT + _THING}
_EXPECTED_SIM_CONNECT = {
    _CLIENT + _THING + "-sim",
    _CLIENT + _THING + "-sim-*",
}
_EXPECTED_CONDITION = {"Bool": {"iot:Connection.Thing.IsAttached": "true"}}


def _as_list(v):
    return [v] if isinstance(v, str) else list(v)


def _action_covers(granted: str, wanted: str) -> bool:
    """IAM action names are case-insensitive and may hold wildcards on either side."""
    g, w = granted.lower(), wanted.lower()
    return fnmatch.fnmatch(w, g) or fnmatch.fnmatch(g, w)


def _connect_statements(doc: dict) -> list[dict]:
    """Every Allow statement whose actions cover ``iot:Connect`` (NotAction counts as covering)."""
    out = []
    for s in doc["Statement"]:
        if s.get("Effect") != "Allow":
            continue
        if "NotAction" in s or any(_action_covers(a, "iot:Connect") for a in _as_list(s.get("Action", []))):
            out.append(s)
    return out


def _resources(stmts: list[dict]) -> set[str]:
    return {r for s in stmts for r in _as_list(s.get("Resource", []))}


def _check(doc: dict, expected: set[str] = _EXPECTED_CONNECT) -> list[str]:
    """Problems with the Connect grant; empty when it matches *expected*."""
    stmts = _connect_statements(doc)
    problems = []
    if len(stmts) != 1:
        problems.append(f"{len(stmts)} statements cover iot:Connect")
    if _resources(stmts) != expected:
        problems.append(f"Connect resources {sorted(_resources(stmts))}")
    if any(s.get("Condition") != _EXPECTED_CONDITION for s in stmts):
        problems.append("Connect condition differs")
    if any(_as_list(s.get("Action", [])) != ["iot:Connect"] for s in stmts):
        problems.append("Connect action differs")
    return problems


def test_exactly_one_statement_carries_connect():
    assert len(_connect_statements(render_device_policy("staging"))) == 1


def test_connect_resource_set_is_the_thing_only():
    assert _resources(_connect_statements(render_device_policy("staging"))) == _EXPECTED_CONNECT


def test_sim_policy_passes_the_check():
    """pre-P4 pin; the P4 commit (T9.1) narrows this to {<thing>-sim-*}."""
    assert _check(render_sim_policy("staging"), _EXPECTED_SIM_CONNECT) == []
    assert _connect_statements(render_sim_policy("staging")) == render_sim_policy("staging")["Statement"]


def test_connect_statement_action_is_exactly_connect():
    stmts = _connect_statements(render_device_policy("staging"))
    assert [_as_list(s.get("Action", [])) for s in stmts] == [["iot:Connect"]]


def test_connect_condition_is_the_thing_binding():
    stmts = _connect_statements(render_device_policy("staging"))
    assert [s.get("Condition") for s in stmts] == [_EXPECTED_CONDITION]


def test_rendered_policy_passes_the_check():
    assert _check(render_device_policy("staging")) == []


def _with(doc: dict, **change) -> dict:
    return {**doc, "Statement": change["statements"](list(doc["Statement"]))}


def test_check_reports_a_wildcard_iot_statement():
    doc = render_device_policy("staging")
    for action in ("iot:*", "IoT:Connect", "iot:Conn*", "*"):
        widened = _with(doc, statements=lambda st, a=action: st + [{"Effect": "Allow", "Action": a, "Resource": "*"}])
        assert _check(widened) != [], action


def test_check_reports_a_removed_condition():
    doc = render_device_policy("staging")

    def drop(st):
        return [({k: v for k, v in s.items() if k != "Condition"} if s in _connect_statements(doc) else s) for s in st]

    assert _check(_with(doc, statements=drop)) == ["Connect condition differs"]


def test_check_reports_a_wildcard_resource():
    doc = render_device_policy("staging")

    def widen(st):
        return [({**s, "Resource": [_CLIENT + "*"]} if s in _connect_statements(doc) else s) for s in st]

    assert _check(_with(doc, statements=widen)) != []
