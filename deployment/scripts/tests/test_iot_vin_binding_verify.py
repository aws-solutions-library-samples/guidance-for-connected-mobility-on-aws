# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for ``iot_vin_binding_verify.py`` — spec T2.2a.

All tests use ``botocore.stub.Stubber`` — no live AWS calls.

Coverage:
  ``TestBuildMatrix``
    - matrix always has at least one DENIED row  (mutant 1: all-ALLOWED fails)
    - client_id is always a.thing_name  (TestAuthorization limitation)
    - sim client ALLOWED row is present
    - every resource family in ``render_device_policy`` has an ALLOWED row
      (anti-drift: a matrix that drops a topic family fails this test)

  ``TestRunTestAuthorization``
    - batches at most _AUTH_INFOS_LIMIT rows per call  (10; Stubber is the oracle)
    - ALLOWED and DENIED decisions are decoded correctly
    - skip_policies is passed as policyNamesToSkip only when non-empty

  ``TestCheckExclusive``
    - returns True for EXCLUSIVE_THING
    - returns False for NON_EXCLUSIVE_THING
    - returns False when the cert is not found in the principal list

  ``TestFindDuplicateVehicleIds``
    - returns empty dict when all vehicleIds are unique
    - returns duplicates when 2+ things share a vehicleId
    - follows nextToken pagination  (mutant 3: ignoring nextToken fails)

  ``TestVerifyVehicle``
    - passes when all rows match, exclusive, and no duplicate
    - fails when not exclusive  (mutant 2: skipping check_exclusive fails)
    - fails when a DENIED row comes back ALLOWED
    - fails when vehicleId is shared with another thing
"""
from __future__ import annotations

import os
import re
import sys

import boto3
import pytest
from botocore.stub import Stubber

# ── Path bootstrap ────────────────────────────────────────────────────────────
# Puts deployment/scripts on the path so we can import the module under test.
_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPTS_DIR, "..", ".."))
_HANDLER_DIR = os.path.join(
    _REPO_ROOT, "modules", "cms_ui", "source", "handlers", "main_api"
)
for _p in (_SCRIPTS_DIR, _HANDLER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from iot_vin_binding_verify import (  # noqa: E402
    _AUTH_INFOS_LIMIT,
    _LIST_THINGS_PAGE_SIZE,
    Vehicle,
    Row,
    build_matrix,
    check_exclusive,
    find_duplicate_vehicle_ids,
    run_test_authorization,
    verify_vehicle,
)
from iot_device_policy import render_device_policy  # noqa: E402

# ── Test fixtures ─────────────────────────────────────────────────────────────

_STAGE = "staging"
_REGION = "us-west-2"
_ACCOUNT = "000000000000"
_CERT_ARN = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:cert/aabbccdd1234"

_A = Vehicle("VIN-TEST-AAAA-0001", "VEH-TEST-A001")
_B = Vehicle("VIN-TEST-BBBB-0002", "VEH-TEST-B002")

_ARN_PREFIX = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:"


def _make_iot_client() -> boto3.client:
    """Return a real boto3 IoT client pointing at a non-existent endpoint.

    The Stubber intercepts all calls before they reach the wire; the endpoint
    value does not matter.
    """
    return boto3.client("iot", region_name=_REGION)


# ── Local evaluator helpers (inline; avoids importing from main_api/tests/) ──


def _substitute(resource_pattern: str, thing_name: str, vehicle_id: str) -> str:
    """Substitute policy variables with concrete values."""
    r = resource_pattern
    r = r.replace("${iot:Connection.Thing.ThingName}", thing_name)
    r = r.replace("${iot:Connection.Thing.Attributes[vehicleId]}", vehicle_id)
    return r


def _iot_match(pattern: str, value: str) -> bool:
    """AWS IoT ARN wildcard matching: ``*`` matches any chars incl. ``/``."""
    escaped = re.sub(r"[.+^${}()|[\]\\]", lambda m: "\\" + m.group(), pattern)
    regex = escaped.replace("*", ".*").replace("?", ".")
    return bool(re.fullmatch(regex, value))


_ASSUME_ROLE = "iot:AssumeRoleWithCertificate"


def _mqtt_allow_statements(doc: dict) -> list[dict]:
    """The Allow statements TestAuthorization can evaluate.

    Drops the SDV OTA S10 credential-provider statement after checking its shape
    (sole action, ``rolealias/`` resources only): TestAuthorization's actionType
    has no value for ``iot:AssumeRoleWithCertificate`` (see
    ``test_test_authorization_cannot_express_assume_role``). Deny statements are
    returned by :func:`_deny_statements`.
    """
    out = []
    for stmt in doc["Statement"]:
        if stmt["Effect"] != "Allow":
            continue
        actions = stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]]
        if _ASSUME_ROLE in actions:
            resources = stmt["Resource"] if isinstance(stmt["Resource"], list) else [stmt["Resource"]]
            assert actions == [_ASSUME_ROLE], f"{_ASSUME_ROLE} must be a statement's sole action: {stmt}"
            assert resources and all(":rolealias/" in r for r in resources), stmt
            continue
        out.append(stmt)
    return out


def _deny_statements(doc: dict) -> list[dict]:
    return [s for s in doc["Statement"] if s["Effect"] == "Deny"]


# ── Stubber response factories ────────────────────────────────────────────────


def _auth_result(action: str, resource_arn: str, decision: str) -> dict:
    """Minimal AuthResult dict suitable for Stubber responses."""
    return {
        "authInfo": {"actionType": action, "resources": [resource_arn]},
        "authDecision": decision,
        "allowed": {"policies": []},
        "denied": {
            "implicitDeny": {"policies": []},
            "explicitDeny": {"policies": []},
        },
        "missingContextValues": [],
    }


def _add_matrix_stubs(
    stubber: Stubber,
    rows: list[Row],
    cert_arn: str,
    skip_policies: list[str],
    *,
    force_allowed_for_denied: bool = False,
) -> None:
    """Add Stubber responses for all test_authorization batches for *rows*.

    Parameters
    ----------
    force_allowed_for_denied:
        If ``True``, return ``"ALLOWED"`` for rows that have ``expected="DENIED"``.
        Used by the "DENIED row comes back ALLOWED" mutant test.
    """
    for batch_start in range(0, len(rows), _AUTH_INFOS_LIMIT):
        batch = rows[batch_start : batch_start + _AUTH_INFOS_LIMIT]
        auth_infos = [
            {"actionType": r.action, "resources": [r.resource_arn]} for r in batch
        ]
        auth_results = []
        for r in batch:
            if force_allowed_for_denied and r.expected == "DENIED":
                decision = "ALLOWED"
            else:
                decision = r.expected  # "ALLOWED" → "ALLOWED"; "DENIED" → "DENIED"
            auth_results.append(_auth_result(r.action, r.resource_arn, decision))
        expected_params: dict = {
            "principal": cert_arn,
            "clientId": batch[0].client_id,
            "authInfos": auth_infos,
        }
        if skip_policies:
            expected_params["policyNamesToSkip"] = skip_policies
        stubber.add_response(
            "test_authorization",
            {"authResults": auth_results},
            expected_params,
        )


def _add_check_exclusive_stub(
    stubber: Stubber,
    thing_name: str,
    cert_arn: str,
    *,
    exclusive: bool,
) -> None:
    """Add a list_thing_principals_v2 stub for *thing_name*."""
    p_type = "EXCLUSIVE_THING" if exclusive else "NON_EXCLUSIVE_THING"
    stubber.add_response(
        "list_thing_principals_v2",
        {"thingPrincipalObjects": [{"principal": cert_arn, "thingPrincipalType": p_type}]},
        {"thingName": thing_name},
    )


def _add_no_duplicates_stub(stubber: Stubber, thing_name: str, vehicle_id: str) -> None:
    """Add a list_things stub returning exactly one thing for the given vehicleId."""
    stubber.add_response(
        "list_things",
        {
            "things": [
                {"thingName": thing_name, "attributes": {"vehicleId": vehicle_id}}
            ]
        },
        {"attributeName": "vehicleId", "maxResults": _LIST_THINGS_PAGE_SIZE},
    )


# ══════════════════════════════════════════════════════════════════════════════
# TestBuildMatrix
# ══════════════════════════════════════════════════════════════════════════════


class TestBuildMatrix:
    """Unit tests for ``build_matrix``."""

    def test_matrix_has_denied_rows(self):
        """build_matrix MUST include DENIED rows.

        Mutant 1 (all-ALLOWED matrix): if ``build_matrix`` returns only
        ``expected="ALLOWED"`` rows, ``verify_vehicle`` passes vacuously even
        when the policy allows vehicle A to reach vehicle B's topics — the
        security property is never checked.  This test catches that mutant.
        """
        rows = build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B, sim_clients=True)
        denied = [r for r in rows if r.expected == "DENIED"]
        assert denied, (
            "build_matrix must return at least one row with expected='DENIED'. "
            "A matrix of only ALLOWED rows cannot detect cross-vehicle access."
        )

    def test_matrix_has_allowed_rows(self):
        """build_matrix must include at least one ALLOWED row per action type."""
        rows = build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B, sim_clients=True)
        allowed = {r.action for r in rows if r.expected == "ALLOWED"}
        assert allowed == {"CONNECT", "PUBLISH", "SUBSCRIBE", "RECEIVE"}, (
            f"Expected ALLOWED rows for all four actions; got {allowed}"
        )

    def test_client_id_is_always_thing_name(self):
        """client_id must be a.thing_name for every row.

        TestAuthorization resolves IoT thing variables only when clientId ==
        thingName (FG1.2).  Using any other client_id would produce
        IMPLICIT_DENY due to missing context values and make DENIED rows
        indistinguishable from actually-denied access.
        """
        rows = build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B, sim_clients=True)
        for row in rows:
            assert row.client_id == _A.thing_name, (
                f"Row {row.action} {row.resource_arn!r} has client_id={row.client_id!r}; "
                f"expected {_A.thing_name!r}."
            )

    def test_sim_connect_resource_is_allowed(self):
        """Connect for {thing}-sim MUST be ALLOWED.

        FWE uses client ID = thing name; the simulator uses {thing}-sim on the
        same certificate.  If the Connect resource for -sim is missing or DENIED,
        every simulator and SOVD session gets reason-code-135.
        """
        rows = build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B, sim_clients=True)
        sim_arn = _ARN_PREFIX + f"client/{_A.thing_name}-sim"
        sim_allowed = [r for r in rows if r.resource_arn == sim_arn and r.expected == "ALLOWED"]
        assert sim_allowed, (
            f"No ALLOWED row for Connect client/{_A.thing_name}-sim in the matrix. "
            f"The simulator's Connect resource must be present and ALLOWED."
        )

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_every_policy_resource_has_allowed_row_in_matrix(self, stage: str):
        """Every resource family in render_device_policy has at least one ALLOWED row.

        Anti-drift test: if ``build_matrix`` is updated to drop a topic family
        while ``render_device_policy`` still grants it, the policy would allow
        untested access.  This test catches that gap.

        Method: for each resource pattern in the rendered policy, substitute A's
        identifiers, then assert at least one ALLOWED row in the matrix whose
        resource_arn is covered by the resulting pattern.
        """
        doc = render_device_policy(stage)
        rows = build_matrix(stage, _REGION, _ACCOUNT, _A, _B, sim_clients=True)
        allowed_rows = [r for r in rows if r.expected == "ALLOWED"]

        _ACTION_MAP = {
            "iot:Connect": "CONNECT",
            "iot:Publish": "PUBLISH",
            "iot:Subscribe": "SUBSCRIBE",
            "iot:Receive": "RECEIVE",
        }

        for stmt in _mqtt_allow_statements(doc):
            raw_actions = stmt.get("Action", [])
            actions = [raw_actions] if isinstance(raw_actions, str) else raw_actions
            resources = stmt.get("Resource", [])
            if isinstance(resources, str):
                resources = [resources]

            for action in actions:
                action_type = _ACTION_MAP.get(action)
                assert action_type, f"Unexpected action {action!r} in policy"

                for resource_pattern in resources:
                    concrete = _substitute(resource_pattern, _A.thing_name, _A.vehicle_id)
                    matching = [
                        r
                        for r in allowed_rows
                        if r.action == action_type
                        and _iot_match(concrete, r.resource_arn)
                    ]
                    assert matching, (
                        f"[{stage}] No ALLOWED row covers policy resource "
                        f"{resource_pattern!r} (expanded: {concrete!r}) "
                        f"for action {action_type}. "
                        f"Add a corresponding row to build_matrix to keep the "
                        f"matrix in sync with the policy."
                    )

    def test_matrix_length_exceeds_auth_infos_limit(self):
        """build_matrix must return more than _AUTH_INFOS_LIMIT rows.

        This ensures ``run_test_authorization`` must actually batch the calls
        rather than sending everything in a single API call.
        """
        rows = build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B, sim_clients=True)
        assert len(rows) > _AUTH_INFOS_LIMIT, (
            f"build_matrix returned only {len(rows)} rows; expected > "
            f"{_AUTH_INFOS_LIMIT} so that batching is exercised."
        )

    def test_stage_appears_in_basic_ingest_rows(self):
        """Stage-specific basic-ingest rule names are rendered for the given stage only."""
        for stage in ("dev", "staging", "prod"):
            rows = build_matrix(stage, _REGION, _ACCOUNT, _A, _B, sim_clients=True)
            ingest_rows = [
                r for r in rows
                if r.action == "PUBLISH" and "$aws/rules/" in r.resource_arn
            ]
            assert ingest_rows, f"[{stage}] No basic-ingest PUBLISH rows found"
            for row in ingest_rows:
                assert f"cms_{stage}_" in row.resource_arn, (
                    f"[{stage}] Basic-ingest row {row.resource_arn!r} does not contain "
                    f"the stage name; rule names must be stage-specific."
                )


# ══════════════════════════════════════════════════════════════════════════════
# TestRunTestAuthorization
# ══════════════════════════════════════════════════════════════════════════════


class TestRunTestAuthorization:
    """Tests for ``run_test_authorization``."""

    def test_batches_at_most_auth_infos_limit_per_call(self):
        """run_test_authorization batches rows into groups of at most _AUTH_INFOS_LIMIT.

        We build _AUTH_INFOS_LIMIT + 1 rows and add exactly two Stubber
        responses (first batch: _AUTH_INFOS_LIMIT rows; second batch: 1 row).
        If the implementation sends all rows in one call, the first Stubber
        response is consumed, the second remains pending, and
        ``assert_no_pending_responses()`` raises.
        """
        iot = _make_iot_client()
        stubber = Stubber(iot)

        # Build _AUTH_INFOS_LIMIT + 1 simple rows with the same action
        rows = [
            Row("CONNECT", _ARN_PREFIX + f"client/THING-{i:02d}", _A.thing_name, "ALLOWED")
            for i in range(_AUTH_INFOS_LIMIT + 1)
        ]
        batch1, batch2 = rows[:_AUTH_INFOS_LIMIT], rows[_AUTH_INFOS_LIMIT:]

        def _resp(batch):
            return {
                "authResults": [
                    _auth_result(r.action, r.resource_arn, "ALLOWED") for r in batch
                ]
            }

        stubber.add_response(
            "test_authorization",
            _resp(batch1),
            {
                "principal": _CERT_ARN,
                "clientId": _A.thing_name,
                "authInfos": [
                    {"actionType": r.action, "resources": [r.resource_arn]} for r in batch1
                ],
            },
        )
        stubber.add_response(
            "test_authorization",
            _resp(batch2),
            {
                "principal": _CERT_ARN,
                "clientId": _A.thing_name,
                "authInfos": [
                    {"actionType": r.action, "resources": [r.resource_arn]} for r in batch2
                ],
            },
        )

        with stubber:
            results = run_test_authorization(iot, _CERT_ARN, rows, [])
            stubber.assert_no_pending_responses()

        assert len(results) == _AUTH_INFOS_LIMIT + 1
        assert all(r["decision"] == "ALLOWED" for r in results)

    def test_allowed_decision_decoded_correctly(self):
        """authDecision='ALLOWED' maps to decision='ALLOWED'."""
        iot = _make_iot_client()
        stubber = Stubber(iot)
        rows = [Row("CONNECT", _ARN_PREFIX + "client/THING-A", _A.thing_name, "ALLOWED")]
        stubber.add_response(
            "test_authorization",
            {"authResults": [_auth_result("CONNECT", rows[0].resource_arn, "ALLOWED")]},
            {
                "principal": _CERT_ARN,
                "clientId": _A.thing_name,
                "authInfos": [{"actionType": "CONNECT", "resources": [rows[0].resource_arn]}],
            },
        )
        with stubber:
            results = run_test_authorization(iot, _CERT_ARN, rows, [])
        assert results[0]["decision"] == "ALLOWED"

    def test_implicit_deny_decoded_as_denied(self):
        """authDecision='IMPLICIT_DENY' maps to decision='DENIED'."""
        iot = _make_iot_client()
        stubber = Stubber(iot)
        rows = [Row("CONNECT", _ARN_PREFIX + "client/THING-B", _A.thing_name, "DENIED")]
        stubber.add_response(
            "test_authorization",
            {"authResults": [_auth_result("CONNECT", rows[0].resource_arn, "IMPLICIT_DENY")]},
            {
                "principal": _CERT_ARN,
                "clientId": _A.thing_name,
                "authInfos": [{"actionType": "CONNECT", "resources": [rows[0].resource_arn]}],
            },
        )
        with stubber:
            results = run_test_authorization(iot, _CERT_ARN, rows, [])
        assert results[0]["decision"] == "DENIED"

    def test_skip_policies_passed_when_non_empty(self):
        """policyNamesToSkip is included when skip_policies is non-empty."""
        iot = _make_iot_client()
        stubber = Stubber(iot)
        rows = [Row("CONNECT", _ARN_PREFIX + "client/THING-A", _A.thing_name, "ALLOWED")]
        skip = ["CMS-Vehicle-IoT-Policy"]
        stubber.add_response(
            "test_authorization",
            {"authResults": [_auth_result("CONNECT", rows[0].resource_arn, "ALLOWED")]},
            {
                "principal": _CERT_ARN,
                "clientId": _A.thing_name,
                "authInfos": [{"actionType": "CONNECT", "resources": [rows[0].resource_arn]}],
                "policyNamesToSkip": skip,
            },
        )
        with stubber:
            results = run_test_authorization(iot, _CERT_ARN, rows, skip)
        assert results[0]["decision"] == "ALLOWED"

    def test_skip_policies_omitted_when_empty(self):
        """policyNamesToSkip is NOT sent when skip_policies is [].

        The Stubber expected_params omit the key; if the implementation
        includes policyNamesToSkip=[] the Stubber raises StubAssertionError.
        """
        iot = _make_iot_client()
        stubber = Stubber(iot)
        rows = [Row("CONNECT", _ARN_PREFIX + "client/THING-A", _A.thing_name, "ALLOWED")]
        # expected_params has no policyNamesToSkip — would fail if implementation adds it
        stubber.add_response(
            "test_authorization",
            {"authResults": [_auth_result("CONNECT", rows[0].resource_arn, "ALLOWED")]},
            {
                "principal": _CERT_ARN,
                "clientId": _A.thing_name,
                "authInfos": [{"actionType": "CONNECT", "resources": [rows[0].resource_arn]}],
            },
        )
        with stubber:
            results = run_test_authorization(iot, _CERT_ARN, rows, [])
        assert results[0]["decision"] == "ALLOWED"

    def test_row_fields_preserved_in_results(self):
        """Results carry the original row fields alongside the decision."""
        iot = _make_iot_client()
        stubber = Stubber(iot)
        rows = [Row("PUBLISH", _ARN_PREFIX + "topic/foo", _A.thing_name, "ALLOWED")]
        stubber.add_response(
            "test_authorization",
            {"authResults": [_auth_result("PUBLISH", rows[0].resource_arn, "ALLOWED")]},
            {
                "principal": _CERT_ARN,
                "clientId": _A.thing_name,
                "authInfos": [{"actionType": "PUBLISH", "resources": [rows[0].resource_arn]}],
            },
        )
        with stubber:
            results = run_test_authorization(iot, _CERT_ARN, rows, [])
        r = results[0]
        assert r["action"] == "PUBLISH"
        assert r["resource_arn"] == rows[0].resource_arn
        assert r["client_id"] == _A.thing_name
        assert r["expected"] == "ALLOWED"
        assert r["decision"] == "ALLOWED"


# ══════════════════════════════════════════════════════════════════════════════
# TestCheckExclusive
# ══════════════════════════════════════════════════════════════════════════════


class TestCheckExclusive:
    """Tests for ``check_exclusive``."""

    def test_returns_true_for_exclusive_thing(self):
        """Returns True when the cert is attached as EXCLUSIVE_THING."""
        iot = _make_iot_client()
        stubber = Stubber(iot)
        stubber.add_response(
            "list_thing_principals_v2",
            {
                "thingPrincipalObjects": [
                    {"principal": _CERT_ARN, "thingPrincipalType": "EXCLUSIVE_THING"}
                ]
            },
            {"thingName": _A.thing_name},
        )
        with stubber:
            result = check_exclusive(iot, _A.thing_name, _CERT_ARN)
        assert result is True

    def test_returns_false_for_non_exclusive_thing(self):
        """Returns False when the cert is attached NON_EXCLUSIVE_THING."""
        iot = _make_iot_client()
        stubber = Stubber(iot)
        stubber.add_response(
            "list_thing_principals_v2",
            {
                "thingPrincipalObjects": [
                    {"principal": _CERT_ARN, "thingPrincipalType": "NON_EXCLUSIVE_THING"}
                ]
            },
            {"thingName": _A.thing_name},
        )
        with stubber:
            result = check_exclusive(iot, _A.thing_name, _CERT_ARN)
        assert result is False

    def test_returns_false_when_cert_not_in_principal_list(self):
        """Returns False when the cert ARN is not among the thing's principals."""
        iot = _make_iot_client()
        stubber = Stubber(iot)
        other_cert = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:cert/other-cert-999"
        stubber.add_response(
            "list_thing_principals_v2",
            {
                "thingPrincipalObjects": [
                    {"principal": other_cert, "thingPrincipalType": "EXCLUSIVE_THING"}
                ]
            },
            {"thingName": _A.thing_name},
        )
        with stubber:
            result = check_exclusive(iot, _A.thing_name, _CERT_ARN)
        assert result is False

    def test_returns_false_when_no_principals(self):
        """Returns False when the thing has no attached principals."""
        iot = _make_iot_client()
        stubber = Stubber(iot)
        stubber.add_response(
            "list_thing_principals_v2",
            {"thingPrincipalObjects": []},
            {"thingName": _A.thing_name},
        )
        with stubber:
            result = check_exclusive(iot, _A.thing_name, _CERT_ARN)
        assert result is False


# ══════════════════════════════════════════════════════════════════════════════
# TestFindDuplicateVehicleIds
# ══════════════════════════════════════════════════════════════════════════════


class TestFindDuplicateVehicleIds:
    """Tests for ``find_duplicate_vehicle_ids``."""

    def test_returns_empty_when_no_duplicates(self):
        """Returns {} when all vehicleIds are unique."""
        iot = _make_iot_client()
        stubber = Stubber(iot)
        stubber.add_response(
            "list_things",
            {
                "things": [
                    {"thingName": "VIN-001", "attributes": {"vehicleId": "VEH-001"}},
                    {"thingName": "VIN-002", "attributes": {"vehicleId": "VEH-002"}},
                ]
            },
            {"attributeName": "vehicleId", "maxResults": 50},
        )
        with stubber:
            result = find_duplicate_vehicle_ids(iot)
        assert result == {}

    def test_returns_duplicate_entry_when_two_things_share_vehicle_id(self):
        """Returns the vehicleId → [thing names] for duplicated vehicleIds."""
        iot = _make_iot_client()
        stubber = Stubber(iot)
        stubber.add_response(
            "list_things",
            {
                "things": [
                    {"thingName": "VIN-001", "attributes": {"vehicleId": "VEH-DUP"}},
                    {"thingName": "VIN-999", "attributes": {"vehicleId": "VEH-DUP"}},
                    {"thingName": "VIN-002", "attributes": {"vehicleId": "VEH-UNIQUE"}},
                ]
            },
            {"attributeName": "vehicleId", "maxResults": 50},
        )
        with stubber:
            result = find_duplicate_vehicle_ids(iot)
        assert "VEH-DUP" in result
        assert set(result["VEH-DUP"]) == {"VIN-001", "VIN-999"}
        assert "VEH-UNIQUE" not in result

    def test_follows_pagination_to_find_cross_page_duplicate(self):
        """Follows nextToken pagination to detect duplicates that span pages.

        Mutant 3 (pagination ignored): an implementation that stops after the
        first page would see only VIN-001 → VEH-DUP and return no duplicates
        (since there's only one thing on page 1 with that vehicleId).
        The correct implementation follows the nextToken and discovers VIN-999
        on page 2, returning VEH-DUP as a duplicate.
        """
        iot = _make_iot_client()
        stubber = Stubber(iot)

        # Page 1: one thing with VEH-DUP; nextToken present
        stubber.add_response(
            "list_things",
            {
                "things": [
                    {"thingName": "VIN-001", "attributes": {"vehicleId": "VEH-DUP"}}
                ],
                "nextToken": "PAGE-2-TOKEN",
            },
            {"attributeName": "vehicleId", "maxResults": 50},
        )
        # Page 2: another thing with VEH-DUP; no nextToken
        stubber.add_response(
            "list_things",
            {
                "things": [
                    {"thingName": "VIN-999", "attributes": {"vehicleId": "VEH-DUP"}}
                ]
            },
            {
                "attributeName": "vehicleId",
                "maxResults": 50,
                "nextToken": "PAGE-2-TOKEN",
            },
        )

        with stubber:
            result = find_duplicate_vehicle_ids(iot)
            stubber.assert_no_pending_responses()

        assert "VEH-DUP" in result, (
            "find_duplicate_vehicle_ids must follow nextToken pagination. "
            "A no-pagination mutant would stop after page 1 and miss the "
            "duplicate on page 2."
        )
        assert set(result["VEH-DUP"]) == {"VIN-001", "VIN-999"}

    def test_single_occurrence_not_in_result(self):
        """vehicleIds with exactly one thing are excluded from the result."""
        iot = _make_iot_client()
        stubber = Stubber(iot)
        stubber.add_response(
            "list_things",
            {
                "things": [
                    {"thingName": "VIN-001", "attributes": {"vehicleId": "VEH-SOLO"}},
                ]
            },
            {"attributeName": "vehicleId", "maxResults": 50},
        )
        with stubber:
            result = find_duplicate_vehicle_ids(iot)
        assert result == {}


# ══════════════════════════════════════════════════════════════════════════════
# TestVerifyVehicle
# ══════════════════════════════════════════════════════════════════════════════


class TestVerifyVehicle:
    """Integration tests for ``verify_vehicle``.

    All three components (TestAuthorization matrix, check_exclusive, and
    find_duplicate_vehicle_ids) are exercised via Stubber.
    """

    def _setup_full_verify(
        self,
        *,
        exclusive: bool = True,
        force_allowed_for_denied: bool = False,
        vehicle_id_for_duplicate: str | None = None,
    ) -> tuple:
        """Return (iot, stubber) for a full verify_vehicle call.

        Parameters
        ----------
        exclusive:
            Whether to stub EXCLUSIVE_THING (True) or NON_EXCLUSIVE_THING.
        force_allowed_for_denied:
            If True, stub DENIED rows as ALLOWED (simulates a broken policy).
        vehicle_id_for_duplicate:
            If set, returns two things sharing this vehicleId from list_things.
        """
        iot = _make_iot_client()
        stubber = Stubber(iot)

        rows = build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B, sim_clients=True)
        _add_matrix_stubs(
            stubber,
            rows,
            _CERT_ARN,
            [],  # skip_policies empty → no policyNamesToSkip in request
            force_allowed_for_denied=force_allowed_for_denied,
        )
        _add_check_exclusive_stub(stubber, _A.thing_name, _CERT_ARN, exclusive=exclusive)

        if vehicle_id_for_duplicate:
            # Two things with the same vehicleId
            stubber.add_response(
                "list_things",
                {
                    "things": [
                        {"thingName": _A.thing_name, "attributes": {"vehicleId": vehicle_id_for_duplicate}},
                        {"thingName": "VIN-OTHER-999", "attributes": {"vehicleId": vehicle_id_for_duplicate}},
                    ]
                },
                {"attributeName": "vehicleId", "maxResults": 50},
            )
        else:
            _add_no_duplicates_stub(stubber, _A.thing_name, _A.vehicle_id)

        return iot, stubber

    def test_passes_on_happy_path(self):
        """verify_vehicle returns passed=True when all checks pass."""
        iot, stubber = self._setup_full_verify()
        with stubber:
            result = verify_vehicle(
                iot, _STAGE, _REGION, _ACCOUNT, _A, _B, _CERT_ARN, [], sim_clients=True
            )
            stubber.assert_no_pending_responses()
        assert result["passed"] is True
        assert result["exclusive"] is True
        assert result["thing"] == _A.thing_name

    def test_fails_when_not_exclusive(self):
        """verify_vehicle returns passed=False when the attachment is NON_EXCLUSIVE.

        Mutant 2 (skipped exclusivity check): an implementation that never calls
        ``check_exclusive`` would return passed=True here, because all
        TestAuthorization rows match.  The correct implementation calls
        ``check_exclusive``, receives False, and sets passed=False.
        """
        iot, stubber = self._setup_full_verify(exclusive=False)
        with stubber:
            result = verify_vehicle(
                iot, _STAGE, _REGION, _ACCOUNT, _A, _B, _CERT_ARN, [], sim_clients=True
            )
            stubber.assert_no_pending_responses()
        assert result["exclusive"] is False, (
            "exclusive should be False when the attachment is NON_EXCLUSIVE_THING"
        )
        assert result["passed"] is False, (
            "passed must be False when not exclusive — an implementation that "
            "skips check_exclusive would incorrectly return True here."
        )

    def test_fails_when_denied_row_comes_back_allowed(self):
        """verify_vehicle returns passed=False when a DENIED row gets ALLOWED.

        Simulates a policy that is too broad (B's topics allowed for A's cert).
        """
        iot, stubber = self._setup_full_verify(force_allowed_for_denied=True)
        with stubber:
            result = verify_vehicle(
                iot, _STAGE, _REGION, _ACCOUNT, _A, _B, _CERT_ARN, [], sim_clients=True
            )
            stubber.assert_no_pending_responses()
        assert result["passed"] is False
        mismatches = [r for r in result["rows"] if r["decision"] != r["expected"]]
        assert mismatches, "Expected at least one mismatch when DENIED rows come back ALLOWED"

    def test_fails_when_vehicle_id_shared_with_another_thing(self):
        """verify_vehicle returns passed=False when a.vehicle_id is used by another thing."""
        iot, stubber = self._setup_full_verify(vehicle_id_for_duplicate=_A.vehicle_id)
        with stubber:
            result = verify_vehicle(
                iot, _STAGE, _REGION, _ACCOUNT, _A, _B, _CERT_ARN, [], sim_clients=True
            )
            stubber.assert_no_pending_responses()
        assert result["passed"] is False

    def test_result_contains_all_row_fields(self):
        """Every row in result["rows"] carries action, resource_arn, client_id, expected, decision."""
        iot, stubber = self._setup_full_verify()
        with stubber:
            result = verify_vehicle(
                iot, _STAGE, _REGION, _ACCOUNT, _A, _B, _CERT_ARN, [], sim_clients=True
            )
        for row in result["rows"]:
            for field in ("action", "resource_arn", "client_id", "expected", "decision"):
                assert field in row, f"Row missing field {field!r}: {row}"


# ── G2F.3: DENIED coverage per policy resource; identity matching (review W12, W13) ──


_ACTION_MAP_G2F3 = {
    "iot:Connect": "CONNECT",
    "iot:Publish": "PUBLISH",
    "iot:Subscribe": "SUBSCRIBE",
    "iot:Receive": "RECEIVE",
}


@pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
def test_every_policy_resource_has_denied_row_for_vehicle_b(stage: str):
    """W13: for every resource the policy grants, the same resource with B's
    identifiers must appear as a DENIED row. 'At least one DENIED row' is not
    enough: a matrix that dropped the cs_product ingest row passed it."""
    doc = render_device_policy(stage)
    rows = build_matrix(stage, _REGION, _ACCOUNT, _A, _B, sim_clients=True)
    denied = [r for r in rows if r.expected == "DENIED"]
    for stmt in _mqtt_allow_statements(doc):
        actions = stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]]
        for action in actions:
            action_type = _ACTION_MAP_G2F3[action]
            for pattern in stmt["Resource"]:
                concrete_b = _substitute(pattern, _B.thing_name, _B.vehicle_id)
                assert any(
                    r.action == action_type and _iot_match(concrete_b, r.resource_arn)
                    for r in denied
                ), f"[{stage}] no DENIED row for {action_type} {concrete_b!r}"


@pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
def test_every_policy_deny_has_denied_row_for_vehicle_a(stage: str):
    """SDV OTA S12: an explicit Deny only matters for the car's OWN resources
    (B's are implicitly denied anyway), so each Deny resource needs a DENIED row
    with A's identifiers, e.g. A publishing its own ``ota/offer``."""
    doc = render_device_policy(stage)
    rows = build_matrix(stage, _REGION, _ACCOUNT, _A, _B, sim_clients=True)
    denies = _deny_statements(doc)
    assert denies, "expected the S12 offer Deny in the rendered policy"
    for stmt in denies:
        for action in stmt["Action"]:
            for pattern in stmt["Resource"]:
                concrete_a = _substitute(pattern, _A.thing_name, _A.vehicle_id)
                assert any(
                    r.action == _ACTION_MAP_G2F3[action] and r.expected == "DENIED"
                    and _iot_match(concrete_a, r.resource_arn)
                    for r in rows
                ), f"[{stage}] no DENIED row for A's {action} {concrete_a!r}"


def test_ota_status_and_inventory_rows_are_allowed():
    """The offer Deny is a carve-out, not a loss of A's other OTA publishes."""
    rows = {(r.action, r.resource_arn): r.expected for r in build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B, sim_clients=True)}
    base = _ARN_PREFIX + f"topic/cms/fleetwise/vehicles/{_A.thing_name}/ota/"
    assert rows[("PUBLISH", base + "offer")] == "DENIED"
    assert rows[("PUBLISH", base + "status")] == "ALLOWED"
    assert rows[("PUBLISH", base + "inventory")] == "ALLOWED"


def test_test_authorization_cannot_express_assume_role():
    """Why the S10 alias Allow has no matrix row. If IoT adds an actionType for
    it, this fails: add an ALLOWED row for A's role alias to build_matrix."""
    model = boto3.session.Session().client("iot", region_name=_REGION)._service_model
    assert set(model.shape_for("ActionType").enum) == {"PUBLISH", "SUBSCRIBE", "RECEIVE", "CONNECT"}


def test_unrelated_client_id_connect_row_is_denied():
    rows = build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B, sim_clients=True)
    assert any(
        r.action == "CONNECT" and r.resource_arn.endswith(":client/random-123")
        and r.expected == "DENIED"
        for r in rows
    )


def test_matrix_rows_are_unique_by_action_and_resource():
    rows = build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B, sim_clients=True)
    keys = [(r.action, r.resource_arn) for r in rows]
    assert len(keys) == len(set(keys))


def _one_batch_rows():
    return build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B, sim_clients=True)[:_AUTH_INFOS_LIMIT]


def _respond(iot, batch, results):
    stubber = Stubber(iot)
    stubber.add_response(
        "test_authorization",
        {"authResults": results},
        {
            "principal": _CERT_ARN,
            "clientId": batch[0].client_id,
            "authInfos": [{"actionType": r.action, "resources": [r.resource_arn]} for r in batch],
        },
    )
    return stubber


@pytest.mark.parametrize("shape", ["short", "empty", "duplicated"])
def test_run_test_authorization_fails_closed_on_incomplete_response(shape):
    """W12: a short, empty, or repeated-result response must never produce a
    result list that could pass; it raises instead."""
    iot = boto3.client("iot", region_name=_REGION, aws_access_key_id="testing",
                       aws_secret_access_key="testing")
    batch = _one_batch_rows()
    full = [_auth_result(r.action, r.resource_arn, r.expected) for r in batch]
    results = {
        "short": full[:-1],
        "empty": [],
        "duplicated": full[:-1] + [full[0]],
    }[shape]
    stubber = _respond(iot, batch, results)
    with stubber, pytest.raises(ValueError):
        run_test_authorization(iot, _CERT_ARN, batch, [])


def test_run_test_authorization_matches_reordered_results_by_identity():
    """W12: results returned in a different order are matched to their rows
    by actionType + resource, not by position."""
    iot = boto3.client("iot", region_name=_REGION, aws_access_key_id="testing",
                       aws_secret_access_key="testing")
    batch = _one_batch_rows()
    results = [_auth_result(r.action, r.resource_arn, r.expected) for r in batch]
    stubber = _respond(iot, batch, list(reversed(results)))
    with stubber:
        out = run_test_authorization(iot, _CERT_ARN, batch, [])
    assert all(o["decision"] == o["expected"] for o in out)
    assert sorted((o["action"], o["resource_arn"]) for o in out) == sorted(
        (r.action, r.resource_arn) for r in batch
    )


def test_verify_vehicle_fails_closed_when_response_is_empty():
    """W12 end to end: an empty TestAuthorization response must fail verify,
    not pass it with zero rows evaluated."""
    iot = boto3.client("iot", region_name=_REGION, aws_access_key_id="testing",
                       aws_secret_access_key="testing")
    rows = build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B, sim_clients=True)
    stubber = Stubber(iot)
    stubber.add_response("test_authorization", {"authResults": []})
    _add_check_exclusive_stub(stubber, _A.thing_name, _CERT_ARN, exclusive=True)
    stubber.add_response("list_things", {"things": []})
    with stubber:
        result = verify_vehicle(iot, _STAGE, _REGION, _ACCOUNT, _A, _B, _CERT_ARN, [], sim_clients=True)
    assert result["passed"] is False
    assert "error" in result
    assert rows  # sanity: the matrix itself is not empty


@pytest.fixture(autouse=True)
def _offline_aws_env(monkeypatch):
    """These tests never call AWS. A shell AWS_PROFILE that names a missing
    profile makes boto3 fail while building clients (review Group 2 Cycle 3),
    so clear it and supply dummy credentials for every test in this file."""
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")


# ── Sim client IDs (issue 2026-12-17-device-policy-sim-client-ids-any-cert) ─────

_OWN_SIM = {_ARN_PREFIX + f"client/{_A.thing_name}-sim",
            _ARN_PREFIX + f"client/{_A.thing_name}-sim-verify01"}


def test_build_matrix_requires_sim_clients():
    with pytest.raises(TypeError):
        build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B)


@pytest.mark.parametrize("sim_clients,expected", [(True, "ALLOWED"), (False, "DENIED")])
def test_own_sim_connect_rows_follow_sim_clients(sim_clients, expected):
    """Without the sim policy, A's own -sim forms must be DENIED: that row is what
    catches a scoped policy that still grants them. Everything else is unchanged."""
    rows = build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B, sim_clients=sim_clients)
    own = {r.resource_arn: r.expected for r in rows if r.resource_arn in _OWN_SIM}
    assert own == {arn: expected for arn in _OWN_SIM}
    other = build_matrix(_STAGE, _REGION, _ACCOUNT, _A, _B, sim_clients=not sim_clients)
    assert [r for r in rows if r.resource_arn not in _OWN_SIM] == \
        [r for r in other if r.resource_arn not in _OWN_SIM]
