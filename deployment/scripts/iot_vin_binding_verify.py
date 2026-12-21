#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Verification helpers for the IoT VIN binding migration — spec T2.2a.

Provides:
  ``Vehicle``                   — NamedTuple (thing_name, vehicle_id)
  ``Row``                       — NamedTuple (action, resource_arn, client_id, expected)
  ``build_matrix``              — build per-vehicle-pair TestAuthorization rows
  ``run_test_authorization``    — batch and dispatch TestAuthorization API calls
  ``check_exclusive``           — confirm EXCLUSIVE_THING certificate attachment
  ``find_duplicate_vehicle_ids`` — detect vehicleId collisions across all things
  ``verify_vehicle``            — full per-vehicle pre-cutover verification

authInfos per-call limit: 10
  Source: botocore IoT service model, ``TestAuthorizationRequest.authInfos``
  shape ``max: 10`` (verified 2026-10-01 from botocore/data/iot/2015-05-28/service-2.json).
  Recorded in ``docs/tech.md`` § "AWS IoT exclusive thing association and scoped
  device policy (verified 2026-10-01)" (T2.2a addition).

Callers:
  ``deployment/scripts/migrate_iot_vin_binding.py`` (T2.2b)
"""
from __future__ import annotations

import os
import sys
from typing import NamedTuple

# ── Path bootstrap — import render_device_policy by path ─────────────────────
# Spec constraint: "Import render_device_policy from
# modules/cms_ui/source/handlers/main_api/iot_device_policy.py by path."
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_HANDLER_DIR = os.path.join(
    _REPO_ROOT, "modules", "cms_ui", "source", "handlers", "main_api"
)
if _HANDLER_DIR not in sys.path:
    sys.path.insert(0, _HANDLER_DIR)

from iot_device_policy import collect_pages, render_device_policy  # noqa: E402

# ── Constants ─────────────────────────────────────────────────────────────────

#: AWS IoT ``TestAuthorization`` ``authInfos`` per-call limit.
#: Source: botocore IoT service model shape ``max: 10``, verified 2026-10-01.
#: See ``docs/tech.md`` § "AWS IoT exclusive thing association" § 3 (T2.2a).
_AUTH_INFOS_LIMIT: int = 10

#: Page size for ``list_things`` pagination.
_LIST_THINGS_PAGE_SIZE: int = 50


# ── Data types ────────────────────────────────────────────────────────────────


class Vehicle(NamedTuple):
    """A vehicle identity used in the verification matrix."""

    thing_name: str   #: IoT Thing name (usually the VIN)
    vehicle_id: str   #: ``vehicleId`` attribute value (e.g. ``MRDN0000000000001``)


class Row(NamedTuple):
    """One entry in the ``TestAuthorization`` verification matrix.

    ``client_id`` is always ``a.thing_name`` for every row because
    ``TestAuthorization`` resolves ``iot:Connection.Thing.*`` variables only
    when ``clientId`` equals the thing name (FG1.2 finding).  The ``{thing}-sim``
    client ID resolves on a live broker with an exclusive attachment (FG1.4), but
    not inside ``TestAuthorization``.  The ``Connect client/{thing}-sim`` *resource*
    is still testable here because topic resources do not depend on the client ID.
    """

    action: str        #: ``"CONNECT" | "PUBLISH" | "SUBSCRIBE" | "RECEIVE"``
    resource_arn: str  #: Concrete ARN (no policy variables; region/account filled in)
    client_id: str     #: Always ``a.thing_name``
    expected: str      #: ``"ALLOWED"`` or ``"DENIED"``


# ── Matrix builder ────────────────────────────────────────────────────────────


def build_matrix(
    stage: str,
    region: str,
    account: str,
    a: Vehicle,
    b: Vehicle,
    *,
    sim_clients: bool,
) -> list[Row]:
    """Return the TestAuthorization verification matrix for vehicle A vs vehicle B.

    ALLOWED rows exercise every topic family vehicle A uses (``inventory.md`` § 2).
    DENIED rows use vehicle B's identifiers for the same resource positions; the
    scoped policy must refuse them (validated in isolation with the broad policy in
    ``policyNamesToSkip``).

    ``client_id`` is fixed to ``a.thing_name`` for every row — see class docstring.

    Parameters
    ----------
    stage:
        Deployment stage string (e.g. ``"staging"``), used in basic-ingest rule names.
    region:
        AWS region (e.g. ``"us-west-2"``), used in ARN prefix.
    account:
        12-digit AWS account ID, used in ARN prefix.
    a:
        Vehicle under test (ALLOWED subject).
    b:
        Cross-vehicle reference (DENIED subject).
    sim_clients:
        Required. Whether the certificate holds ``CMS-Vehicle-IoT-Policy-Sim``.
        ``True`` expects A's ``{thing}-sim`` / ``{thing}-sim-<run>`` Connect rows
        ALLOWED; ``False`` expects them DENIED, which is what catches a scoped
        policy that still grants them
        (issue 2026-12-17-device-policy-sim-client-ids-any-cert).

    Returns
    -------
    list[Row]
        Rows ordered Connect → Publish → Subscribe → Receive.  Total count > 10 so
        ``run_test_authorization`` must batch them.
    """
    p = f"arn:aws:iot:{region}:{account}:"
    cid = a.thing_name  # fixed for every row (see class docstring)

    def _r(action: str, arn: str, expected: str) -> Row:
        return Row(action, arn, cid, expected)

    own_sim = "ALLOWED" if sim_clients else "DENIED"

    return [
        # ── iot:Connect ──────────────────────────────────────────────────────
        # FWE connects as {thing}; the vehicle-ecu sidecar as {thing}-sim and
        # each simulation run as {thing}-sim-<run> on the same certificate
        # (issues/2026-10-08-sim-mqtt-duplicate-client-id). The two -sim forms
        # come only from CMS-Vehicle-IoT-Policy-Sim, so they are ALLOWED for A
        # only when the certificate holds it (sim_clients); all DENIED for B.
        # An unrelated client ID (neither A nor B) must also be refused, and so
        # must an ID that only looks like A's ({thing}-simX).
        _r("CONNECT", p + f"client/{a.thing_name}",     "ALLOWED"),
        _r("CONNECT", p + f"client/{a.thing_name}-sim", own_sim),
        _r("CONNECT", p + f"client/{a.thing_name}-sim-verify01", own_sim),
        _r("CONNECT", p + f"client/{b.thing_name}",     "DENIED"),
        _r("CONNECT", p + f"client/{b.thing_name}-sim", "DENIED"),
        _r("CONNECT", p + f"client/{b.thing_name}-sim-verify01", "DENIED"),
        _r("CONNECT", p + f"client/{a.thing_name}-simX", "DENIED"),
        _r("CONNECT", p + "client/random-123",           "DENIED"),

        # ── iot:Publish — FWE telemetry (ThingName keyed) ────────────────────
        # Covers: signals, checkins, last_known_states/data (all under vehicles/*)
        _r("PUBLISH", p + f"topic/cms/fleetwise/vehicles/{a.thing_name}/signals",            "ALLOWED"),
        _r("PUBLISH", p + f"topic/cms/fleetwise/vehicles/{b.thing_name}/signals",            "DENIED"),
        _r("PUBLISH", p + f"topic/cms/fleetwise/vehicles/{a.thing_name}/checkins",           "ALLOWED"),
        _r("PUBLISH", p + f"topic/cms/fleetwise/vehicles/{a.thing_name}/last_known_states/data", "ALLOWED"),

        # ── iot:Publish — SDV OTA (S12) ──────────────────────────────────────
        # The explicit Deny carves A's own offer topic out of its vehicles/*
        # Publish grant; status and inventory stay allowed. The S10 Allow of
        # iot:AssumeRoleWithCertificate has no row: TestAuthorization's
        # actionType is CONNECT | PUBLISH | SUBSCRIBE | RECEIVE only.
        _r("PUBLISH", p + f"topic/cms/fleetwise/vehicles/{a.thing_name}/ota/offer",     "DENIED"),
        _r("PUBLISH", p + f"topic/cms/fleetwise/vehicles/{a.thing_name}/ota/status",    "ALLOWED"),
        _r("PUBLISH", p + f"topic/cms/fleetwise/vehicles/{a.thing_name}/ota/inventory", "ALLOWED"),

        # ── iot:Publish — FWE commands response (ThingName keyed) ────────────
        # executions/* wildcard covers both response/protobuf and sovd/response.
        _r("PUBLISH", p + f"topic/cms/commands/things/{a.thing_name}/executions/exec-001/response/protobuf", "ALLOWED"),
        _r("PUBLISH", p + f"topic/cms/commands/things/{b.thing_name}/executions/exec-001/response/protobuf", "DENIED"),
        _r("PUBLISH", p + f"topic/cms/commands/things/{a.thing_name}/executions/exec-002/sovd/response",     "ALLOWED"),

        # ── iot:Publish — simulator basic-ingest (vehicleId keyed) ───────────
        # Both MSK and CS-product rules carry the vehicleId as the topic suffix.
        # Each rule needs both an ALLOWED row (A's vehicleId) and a DENIED row
        # (B's vehicleId) so that cross-vehicle ingest is tested.
        _r("PUBLISH", p + f"topic/$aws/rules/cms_{stage}_iot_msk_rule/{a.vehicle_id}",                        "ALLOWED"),
        _r("PUBLISH", p + f"topic/$aws/rules/cms_{stage}_iot_msk_rule/{b.vehicle_id}",                        "DENIED"),
        _r("PUBLISH", p + f"topic/$aws/rules/cms_{stage}_cs_product_meridian_ev_rule/{a.vehicle_id}",         "ALLOWED"),
        _r("PUBLISH", p + f"topic/$aws/rules/cms_{stage}_cs_product_meridian_ev_rule/{b.vehicle_id}",         "DENIED"),

        # ── iot:Publish — actuator command response (vehicleId keyed) ────────
        _r("PUBLISH", p + f"topic/cms/commands/{a.vehicle_id}/response", "ALLOWED"),
        _r("PUBLISH", p + f"topic/cms/commands/{b.vehicle_id}/response", "DENIED"),

        # ── iot:Subscribe — FWE collection/decode/LKS (ThingName keyed) ──────
        _r("SUBSCRIBE", p + f"topicfilter/cms/fleetwise/vehicles/{a.thing_name}/collection_schemes",     "ALLOWED"),
        _r("SUBSCRIBE", p + f"topicfilter/cms/fleetwise/vehicles/{b.thing_name}/collection_schemes",     "DENIED"),
        _r("SUBSCRIBE", p + f"topicfilter/cms/fleetwise/vehicles/{a.thing_name}/decoder_manifests",      "ALLOWED"),
        _r("SUBSCRIBE", p + f"topicfilter/cms/fleetwise/vehicles/{a.thing_name}/last_known_states/config", "ALLOWED"),

        # ── iot:Subscribe — FWE commands (ThingName keyed) ───────────────────
        # MQTT '+' in the topicfilter ARN is a literal; IoT Core uses * in policy.
        _r("SUBSCRIBE", p + f"topicfilter/cms/commands/things/{a.thing_name}/executions/+/request/protobuf", "ALLOWED"),
        _r("SUBSCRIBE", p + f"topicfilter/cms/commands/things/{b.thing_name}/executions/+/request/protobuf", "DENIED"),
        _r("SUBSCRIBE", p + f"topicfilter/cms/commands/things/{a.thing_name}/executions/+/sovd/request",     "ALLOWED"),

        # ── iot:Subscribe — actuator command request (vehicleId keyed) ───────
        _r("SUBSCRIBE", p + f"topicfilter/cms/commands/{a.vehicle_id}/request", "ALLOWED"),
        _r("SUBSCRIBE", p + f"topicfilter/cms/commands/{b.vehicle_id}/request", "DENIED"),

        # ── iot:Receive — FWE (ThingName keyed) ──────────────────────────────
        _r("RECEIVE", p + f"topic/cms/fleetwise/vehicles/{a.thing_name}/collection_schemes",     "ALLOWED"),
        _r("RECEIVE", p + f"topic/cms/fleetwise/vehicles/{b.thing_name}/collection_schemes",     "DENIED"),
        _r("RECEIVE", p + f"topic/cms/fleetwise/vehicles/{a.thing_name}/decoder_manifests",      "ALLOWED"),
        _r("RECEIVE", p + f"topic/cms/fleetwise/vehicles/{a.thing_name}/last_known_states/config", "ALLOWED"),
        _r("RECEIVE", p + f"topic/cms/commands/things/{a.thing_name}/executions/exec-003/request/protobuf", "ALLOWED"),
        _r("RECEIVE", p + f"topic/cms/commands/things/{b.thing_name}/executions/exec-003/request/protobuf", "DENIED"),
        _r("RECEIVE", p + f"topic/cms/commands/things/{a.thing_name}/executions/exec-004/sovd/request",     "ALLOWED"),

        # ── iot:Receive — actuator command request (vehicleId keyed) ─────────
        _r("RECEIVE", p + f"topic/cms/commands/{a.vehicle_id}/request", "ALLOWED"),
        _r("RECEIVE", p + f"topic/cms/commands/{b.vehicle_id}/request", "DENIED"),
    ]


# ── TestAuthorization dispatcher ──────────────────────────────────────────────


def run_test_authorization(
    iot,
    cert_arn: str,
    rows: list[Row],
    skip_policies: list[str],
) -> list[dict]:
    """Dispatch TestAuthorization for all rows, batching within the per-call limit.

    AWS IoT ``TestAuthorization`` accepts at most ``_AUTH_INFOS_LIMIT`` (10)
    ``authInfos`` per call (botocore service-2.json, shape max=10, 2026-10-01).
    Large matrices are split into batches of 10 and results merged in order.

    Parameters
    ----------
    iot:
        A boto3 IoT client.
    cert_arn:
        Certificate ARN used as the principal for every batch.
    rows:
        Ordered rows from ``build_matrix``.  All rows MUST share the same
        ``client_id`` (which is ``a.thing_name`` by construction).
    skip_policies:
        Policy names to exclude from evaluation (passed as
        ``policyNamesToSkip``).  Pass the broad policy name here to evaluate
        the scoped policy in isolation.  If empty, the parameter is omitted.

    Returns
    -------
    list[dict]
        One dict per row, preserving order.  Each dict contains the row's
        ``action``, ``resource_arn``, ``client_id``, and ``expected`` fields
        plus ``"decision": "ALLOWED" | "DENIED"``.
    """
    results: list[dict] = []

    for batch_start in range(0, len(rows), _AUTH_INFOS_LIMIT):
        batch = rows[batch_start : batch_start + _AUTH_INFOS_LIMIT]

        auth_infos = [
            {"actionType": row.action, "resources": [row.resource_arn]}
            for row in batch
        ]
        call_kwargs: dict = {
            "principal": cert_arn,
            "clientId": batch[0].client_id,
            "authInfos": auth_infos,
        }
        if skip_policies:
            call_kwargs["policyNamesToSkip"] = skip_policies

        response = iot.test_authorization(**call_kwargs)
        auth_results = response["authResults"]

        # W12 fix — fail closed on count mismatch.
        # A short or empty response silently drops unmatched rows when using
        # positional zip; all([]) is True, so verify_vehicle would pass
        # vacuously.  Require an exact count so nothing is skipped.
        if len(auth_results) != len(batch):
            raise ValueError(
                f"TestAuthorization returned {len(auth_results)} result(s) for "
                f"{len(batch)} authInfo(s) in this batch; fail closed to avoid "
                f"silently dropping unmatched rows."
            )

        # W12 fix — match by authInfo identity, not by position.
        # AWS may return authResults in any order.  Build a lookup keyed on
        # (actionType, resources[0]) so each result is matched to the correct row
        # regardless of the order the API chooses.
        row_by_key: dict[tuple[str, str], Row] = {
            (row.action, row.resource_arn): row for row in batch
        }
        if len(row_by_key) != len(batch):
            raise ValueError(
                "build_matrix produced two rows with the same action and resource in "
                "one batch; results could not be matched unambiguously."
            )
        for auth_result in auth_results:
            ai = auth_result.get("authInfo", {})
            action_type = ai.get("actionType", "")
            resources = ai.get("resources") or []
            resource_arn = resources[0] if resources else ""
            # pop, not get: each row may be matched exactly once, so a response
            # that repeats one result and omits another fails closed.
            row = row_by_key.pop((action_type, resource_arn), None)
            if row is None:
                raise ValueError(
                    f"TestAuthorization returned an unrecognised authInfo "
                    f"(actionType={action_type!r}, resource={resource_arn!r}); "
                    f"fail closed."
                )
            raw_decision = auth_result.get("authDecision", "IMPLICIT_DENY")
            decision = "ALLOWED" if raw_decision == "ALLOWED" else "DENIED"
            results.append(
                {
                    "action": row.action,
                    "resource_arn": row.resource_arn,
                    "client_id": row.client_id,
                    "expected": row.expected,
                    "decision": decision,
                }
            )

    return results


# ── Exclusivity check ─────────────────────────────────────────────────────────


def check_exclusive(iot, thing_name: str, cert_arn: str) -> bool:
    """Return ``True`` if ``cert_arn`` is attached to ``thing_name`` as ``EXCLUSIVE_THING``.

    Uses ``list_thing_principals_v2`` to read the attachment type.  Returns
    ``False`` when the certificate is not attached or is attached
    ``NON_EXCLUSIVE_THING``.
    """
    response = iot.list_thing_principals_v2(thingName=thing_name)
    for obj in response.get("thingPrincipalObjects", []):
        if obj.get("principal") == cert_arn:
            return obj.get("thingPrincipalType") == "EXCLUSIVE_THING"
    return False


# ── Duplicate vehicleId detector ──────────────────────────────────────────────


def find_duplicate_vehicle_ids(iot) -> dict[str, list[str]]:
    """Return vehicleId → [thing names] for every vehicleId shared by 2+ things.

    Paginates through all things with a ``vehicleId`` attribute using
    ``list_things(attributeName="vehicleId")``.  A ``nextToken`` in the
    response is followed to the end so that a duplicate that falls on a page
    boundary is not missed.

    Returns
    -------
    dict[str, list[str]]
        Empty if there are no duplicates.  Only entries with ≥ 2 thing names
        are returned.
    """
    vid_to_things: dict[str, list[str]] = {}
    # collect_pages raises instead of looping on a response it cannot page on
    # (issue 2026-10-02-iot-create-path-list-things-loop-never-ends-on-mock).
    things = collect_pages(
        iot.list_things,
        "things",
        attributeName="vehicleId",
        maxResults=_LIST_THINGS_PAGE_SIZE,
    )
    for thing in things:
        vid = thing.get("attributes", {}).get("vehicleId")
        if vid:
            vid_to_things.setdefault(vid, []).append(thing["thingName"])

    return {vid: names for vid, names in vid_to_things.items() if len(names) >= 2}


# ── Full vehicle verifier ─────────────────────────────────────────────────────


def verify_vehicle(
    iot,
    stage: str,
    region: str,
    account: str,
    a: Vehicle,
    b: Vehicle,
    cert_arn: str,
    skip_policies: list[str],
    *,
    sim_clients: bool,
) -> dict:
    """Run full pre-cutover verification for vehicle A.

    Checks:
    1. Every row in ``build_matrix`` matches the ``TestAuthorization`` decision.
    2. ``cert_arn`` is attached to ``a.thing_name`` as ``EXCLUSIVE_THING``.
    3. ``a.vehicle_id`` is not shared with any other thing.

    All three must hold for ``"passed": True``.

    Parameters
    ----------
    iot:
        A boto3 IoT client.
    stage, region, account:
        Used by ``build_matrix``.
    a:
        Vehicle under test.
    b:
        Cross-vehicle reference for DENIED rows.
    cert_arn:
        Certificate ARN attached to ``a``.
    skip_policies:
        Broad policy name(s) to skip so the scoped policy is evaluated alone.
    sim_clients:
        Required; passed to ``build_matrix``. Whether ``cert_arn`` holds
        ``CMS-Vehicle-IoT-Policy-Sim``.

    Returns
    -------
    dict
        ``{"thing": str, "passed": bool, "exclusive": bool, "rows": list[dict]}``
    """
    rows = build_matrix(stage, region, account, a, b, sim_clients=sim_clients)
    try:
        row_results = run_test_authorization(iot, cert_arn, rows, skip_policies)
        error = None
    except ValueError as exc:
        # Fail closed: an unmatched or short TestAuthorization response is a
        # failed verify, never a crash that loses the other vehicles' results.
        row_results, error = [], str(exc)
    exclusive = check_exclusive(iot, a.thing_name, cert_arn)
    duplicates = find_duplicate_vehicle_ids(iot)

    # Every matrix row must have been evaluated; all([]) would otherwise pass.
    rows_all_match = bool(rows) and len(row_results) == len(rows) and all(
        r["decision"] == r["expected"] for r in row_results
    )
    no_duplicate = a.vehicle_id not in duplicates
    passed = rows_all_match and exclusive and no_duplicate

    result = {
        "thing": a.thing_name,
        "passed": passed,
        "exclusive": exclusive,
        "rows": row_results,
    }
    if error:
        result["error"] = error
    return result
