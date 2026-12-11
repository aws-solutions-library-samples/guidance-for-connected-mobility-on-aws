# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Single source of truth for the CMS-Vehicle-IoT-Policy-Scoped document and the
post-mint provisioning sequence.

Spec: `.kiro/specs/2026-10-01-cms-iot-device-policy-vin-binding/spec.md` § Design 1–2

Callers:
  - ``main_api/index.py`` ``_issue_vehicle_certificate`` (inline sequence; lookups via ``list_things_with_vehicle_id``)
  - ``main_api/vehicle_cert_provision.py`` ``make_shared_helper_writer`` (operator scripts:
    ``deployment/scripts/provision_vehicle_certificate.py``, CMS->ADP stage 2's live-tier roster)
  - ``services/simulation/enhanced_historical_data_injector.py``
  - ``deployment/scripts/migrate_iot_vin_binding.py`` (Group 2 T2.2)

The policy binds every topic to the connecting vehicle via IoT thing policy
variables.  Exclusive association (set during provisioning) is required so that
``{vin}`` (FWE), ``{vin}-sim`` (the vehicle-ecu presence sidecar) and
``{vin}-sim-<run>`` (one per simulation run: the fwe-simulator trip task and the
MQTT Direct worker) resolve the thing context from the certificate alone, not
from the client ID.  Each simulator process needs its own client ID because AWS
IoT drops the older of two sessions that share one
(issues/2026-10-08-sim-mqtt-duplicate-client-id).

``-sim-*`` follows the thing name, so the only other-thing client IDs it can
reach are those of a thing whose own name starts with ``{vin}-sim-``; the exact
``-sim`` resource already reaches a thing named ``{vin}-sim``.  Thing names are
17-character VINs (22 of 22 on staging, 2026-10-08), which contain no ``-``.

Resource list derived from ``inventory.md`` § 5.  Character count:
  len(''.join(json.dumps(render_device_policy('staging')).split())) == 1560
  (well under the 2047-character ceiling measured in T1.1).
"""
from __future__ import annotations

import json

SCOPED_POLICY_NAME = "CMS-Vehicle-IoT-Policy-Scoped"
LEGACY_POLICY_NAME = "CMS-Vehicle-IoT-Policy"

# Policy-variable shorthands for readability and to avoid typos.
_T = "${iot:Connection.Thing.ThingName}"
_V = "${iot:Connection.Thing.Attributes[vehicleId]}"
_P = "arn:aws:iot:*:*:"


def render_device_policy(stage: str) -> dict:
    """Return the scoped IoT device policy document for *stage*.

    The document uses IoT thing policy variables so each vehicle can only
    reach its own topics.  Stage-specific basic-ingest rule names are
    rendered for the given stage only (spec § Decision constraint).

    Parameters
    ----------
    stage:
        Deployment stage string, e.g. ``"dev"``, ``"staging"``, ``"prod"``.
        Controls the basic-ingest rule names in the Publish statement.

    Returns
    -------
    dict
        A Python dict suitable for ``json.dumps(...)``.  The caller is
        responsible for serialising it when passing to IoT API calls.
    """
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["iot:Connect"],
                "Resource": [
                    _P + "client/" + _T,
                    _P + "client/" + _T + "-sim",
                    _P + "client/" + _T + "-sim-*",
                ],
                "Condition": {
                    "Bool": {"iot:Connection.Thing.IsAttached": "true"},
                },
            },
            {
                "Effect": "Allow",
                "Action": ["iot:Publish"],
                "Resource": [
                    _P + f"topic/$aws/rules/cms_{stage}_iot_msk_rule/" + _V,
                    _P + f"topic/$aws/rules/cms_{stage}_cs_product_meridian_ev_rule/" + _V,
                    _P + "topic/cms/fleetwise/vehicles/" + _T + "/*",
                    _P + "topic/cms/commands/things/" + _T + "/executions/*",
                    _P + "topic/cms/commands/" + _V + "/response",
                ],
            },
            {
                "Effect": "Allow",
                "Action": ["iot:Subscribe"],
                "Resource": [
                    _P + "topicfilter/cms/fleetwise/vehicles/" + _T + "/*",
                    _P + "topicfilter/cms/commands/things/" + _T + "/executions/*",
                    _P + "topicfilter/cms/commands/" + _V + "/request",
                ],
            },
            {
                "Effect": "Allow",
                "Action": ["iot:Receive"],
                "Resource": [
                    _P + "topic/cms/fleetwise/vehicles/" + _T + "/*",
                    _P + "topic/cms/commands/things/" + _T + "/executions/*",
                    _P + "topic/cms/commands/" + _V + "/request",
                ],
            },
        ],
    }


def policy_size(doc: dict) -> int:
    """Return the policy document size as AWS IoT counts it: characters excluding whitespace.

    AWS IoT Core enforces a limit of 2047 non-whitespace characters (T1.1
    measured that exactly 2048 is rejected).  Use this helper in tests to
    compare against that threshold.

    Parameters
    ----------
    doc:
        The policy document dict (as returned by ``render_device_policy``).

    Returns
    -------
    int
        Number of non-whitespace characters in the JSON serialisation.
    """
    return len("".join(json.dumps(doc).split()))



# ---------------------------------------------------------------------------
# Paging through IoT list APIs
#
# Issue 2026-10-02-iot-create-path-list-things-loop-never-ends-on-mock: loops
# that stopped only when ``resp.get("nextToken")`` was falsy never ended on a
# MagicMock client, and would hold POST /vehicles until the Lambda timeout if
# the service kept returning a token. Every list call in this spec's code goes
# through ``collect_pages``, which ends or raises on every response shape.
# ---------------------------------------------------------------------------

# A vehicleId should match one thing; 20 pages of matches is already a fault.
VEHICLE_ID_LOOKUP_MAX_PAGES = 20
_DEFAULT_MAX_PAGES = 1000


def collect_pages(call, result_key: str, *, max_pages: int = _DEFAULT_MAX_PAGES, **kwargs) -> list:
    """Call a paginated IoT list API until ``nextToken`` stops; return every item.

    ``call`` is the bound client method (e.g. ``iot.list_things``); ``kwargs``
    are passed to every call, plus ``nextToken`` after the first page.

    Paging ends when ``nextToken`` is absent, ``None`` or an empty string. Raises
    ``RuntimeError`` rather than looping when a response cannot be trusted:
    ``result_key`` is not a list, ``nextToken`` is present and not a string, a
    ``nextToken`` repeats, or more than ``max_pages`` pages arrive. Callers that
    check uniqueness therefore fail closed. AWS SDK errors propagate unchanged.
    """
    items: list = []
    seen: set = set()
    for _ in range(max_pages):
        resp = call(**kwargs)
        page = resp.get(result_key, [])
        if not isinstance(page, list):
            raise RuntimeError(
                f"IoT list response field {result_key!r} is not a list; refusing to trust it"
            )
        items.extend(page)
        token = resp.get("nextToken")
        if token is None or token == "":
            return items
        if not isinstance(token, str):
            raise RuntimeError("IoT list response nextToken is not a string; refusing to page on it")
        if token in seen:
            raise RuntimeError("IoT list response repeated a nextToken; refusing to loop")
        seen.add(token)
        kwargs = {**kwargs, "nextToken": token}
    raise RuntimeError(f"IoT list response ran past {max_pages} pages; refusing to continue")


def list_things_with_vehicle_id(iot_client, vehicle_id: str) -> list:
    """Every thing whose ``vehicleId`` attribute equals ``vehicle_id`` (exact match, all pages)."""
    return collect_pages(
        iot_client.list_things,
        "things",
        max_pages=VEHICLE_ID_LOOKUP_MAX_PAGES,
        attributeName="vehicleId",
        attributeValue=vehicle_id,
    )


# ---------------------------------------------------------------------------
# Shared provisioning helpers (spec § Design 2)
#
# These helpers implement the post-mint sequence that every certificate-minting
# path must follow.  main_api/index.py keeps its own inline copy of the sequence
# (the parity test in tests/test_issue_vehicle_certificate_scoped.py pins the
# two together); both use ``list_things_with_vehicle_id`` for the lookups.
# ---------------------------------------------------------------------------


def check_vehicleid_unique(iot_client, vehicle_id: str, thing_name: str) -> None:
    """Pre-mint uniqueness check (spec § Design 2).

    Raise ``ValueError`` if any IoT thing *other than* ``thing_name`` already
    carries ``vehicle_id`` as its ``vehicleId`` attribute.  Follows all pages.
    Any AWS SDK error (including ``AccessDenied``) propagates unchanged so the
    caller always fails closed.

    Parameters
    ----------
    iot_client:
        An IoT boto3 client (real or ``botocore.stub.Stubber``-backed).
    vehicle_id:
        The vehicleId attribute value to check (e.g. ``"MRDN0000000000015"``).
    thing_name:
        The VIN / IoT Thing name being provisioned; self-matches are not a
        conflict.

    Raises
    ------
    ValueError
        If another thing already carries ``vehicle_id``.
    RuntimeError
        If the ``list_things`` responses cannot be paged safely (see
        ``collect_pages``).
    """
    for t in list_things_with_vehicle_id(iot_client, vehicle_id):
        if t["thingName"] != thing_name:
            raise ValueError(
                f"vehicleId {vehicle_id!r} already assigned to another "
                f"vehicle (...{t['thingName'][-4:]})"
            )


def post_mint_provision(
    iot_client,
    stage: str,
    thing_name: str,
    vehicle_id: str,
    cert_arn: str,
) -> None:
    """Execute the post-mint provisioning sequence (spec § Design 2).

    Called immediately after ``create_keys_and_certificate`` succeeds.
    Performs exactly the same steps as ``main_api/index.py``
    ``_issue_vehicle_certificate`` (post-certificate section):

    1. ``create_thing(thingName, attributePayload={"attributes": {"vehicleId": vehicle_id}})``,
       or ``update_thing(merge=True)`` when the thing already exists.
    2. Post-write uniqueness re-check: if another thing now carries the same
       ``vehicle_id``, remove this thing's attribute and raise ``ValueError``.
    3. Ensure ``CMS-Vehicle-IoT-Policy-Scoped`` exists and is current for
       *stage* (create or republish-on-drift).
    4. ``attach_thing_principal(thingName, cert_arn,
       thingPrincipalType="EXCLUSIVE_THING")``.
    5. ``attach_principal_policy(SCOPED_POLICY_NAME, cert_arn)``.

    Parameters
    ----------
    iot_client:
        An IoT boto3 client (real or ``botocore.stub.Stubber``-backed).
    stage:
        Deployment stage, e.g. ``"staging"``.  Passed to
        ``render_device_policy`` for stage-specific basic-ingest ARNs.
    thing_name:
        IoT Thing name (= VIN).
    vehicle_id:
        The ``vehicleId`` attribute value (e.g. ``"MRDN0000000000015"``).
    cert_arn:
        ARN of the just-minted certificate to attach.

    Raises
    ------
    ValueError
        On a post-write ``vehicleId`` conflict.
    RuntimeError
        If the post-write ``list_things`` responses cannot be paged safely
        (see ``collect_pages``); nothing is attached.
    Exception
        Any other AWS SDK error propagates unchanged.
    """
    # Step 1: create or update thing with vehicleId attribute
    try:
        iot_client.create_thing(
            thingName=thing_name,
            attributePayload={"attributes": {"vehicleId": vehicle_id}},
        )
    except iot_client.exceptions.ResourceAlreadyExistsException:
        iot_client.update_thing(
            thingName=thing_name,
            attributePayload={
                "attributes": {"vehicleId": vehicle_id},
                "merge": True,
            },
        )

    # Step 2: post-write uniqueness re-check
    all_pw = list_things_with_vehicle_id(iot_client, vehicle_id)
    conflicts = [t for t in all_pw if t["thingName"] != thing_name]
    if conflicts:
        # Remove this thing's attribute so neither side owns the vehicleId.
        # An empty string value removes the attribute from the search index
        # (per AWS IoT update_thing docs).
        iot_client.update_thing(
            thingName=thing_name,
            attributePayload={"attributes": {"vehicleId": ""}, "merge": True},
        )
        raise ValueError(
            f"vehicleId conflict detected after write with {len(conflicts)} other "
            f"vehicle(s) ({', '.join('...' + t['thingName'][-4:] for t in conflicts)})"
        )

    # Step 3: ensure scoped policy exists and is current for this stage
    _ensure_scoped_policy(iot_client, stage)

    # Step 4: bind certificate to thing exclusively
    iot_client.attach_thing_principal(
        thingName=thing_name,
        principal=cert_arn,
        thingPrincipalType="EXCLUSIVE_THING",
    )

    # Step 5: attach scoped policy to certificate
    iot_client.attach_principal_policy(
        policyName=SCOPED_POLICY_NAME,
        principal=cert_arn,
    )


def _ensure_scoped_policy(iot_client, stage: str) -> None:
    """Create or republish-on-drift ``CMS-Vehicle-IoT-Policy-Scoped`` for *stage*.

    Mirrors the policy-ensure block in ``main_api/index.py``
    ``_issue_vehicle_certificate``.  Uses 5-LRU version management: trims the
    oldest non-default version before creating a new one when at the 5-version
    cap.

    Parameters
    ----------
    iot_client:
        An IoT boto3 client (real or Stubber-backed).
    stage:
        Deployment stage string.  Determines the basic-ingest rule names in
        the rendered document.
    """
    doc = render_device_policy(stage)
    desired = json.dumps(doc, sort_keys=True, separators=(",", ":"))
    try:
        iot_client.create_policy(
            policyName=SCOPED_POLICY_NAME,
            policyDocument=json.dumps(doc),
        )
    except iot_client.exceptions.ResourceAlreadyExistsException:
        try:
            live = iot_client.get_policy(policyName=SCOPED_POLICY_NAME)
            live_doc = json.dumps(
                json.loads(live["policyDocument"]),
                sort_keys=True,
                separators=(",", ":"),
            )
        except Exception:
            live_doc = ""
        if live_doc != desired:
            vers = iot_client.list_policy_versions(
                policyName=SCOPED_POLICY_NAME
            ).get("policyVersions", [])
            non_default = sorted(
                [v for v in vers if not v.get("isDefaultVersion")],
                key=lambda v: v.get("createDate"),
            )
            while len(vers) >= 5 and non_default:
                oldest = non_default.pop(0)
                iot_client.delete_policy_version(
                    policyName=SCOPED_POLICY_NAME,
                    policyVersionId=oldest["versionId"],
                )
                vers = [v for v in vers if v["versionId"] != oldest["versionId"]]
            iot_client.create_policy_version(
                policyName=SCOPED_POLICY_NAME,
                policyDocument=json.dumps(doc),
                setAsDefault=True,
            )
