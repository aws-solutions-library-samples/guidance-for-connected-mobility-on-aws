# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""IoT re-mint step for the re-VIN migration.

Spec: ADP ``.kiro/specs/2026-09-30-cms-adp-convergence-stage1`` task 2.5b, decisions.md
2026-10-02 decision 6 ("IoT re-VIN re-mints, it does not move") and the CMS re-VIN area
rulings (decisions.md "CMS re-VIN area session").

For one DEM vehicle whose IoT thing is named by its old VIN, ``remint_vehicle`` moves the
vehicle to a new thing named by its new VIN with a freshly minted certificate, then retires
the old certificate and the old thing. The vehicle's ``vehicleId`` does not change.

State machine
-------------
The state lives in the vehicle's ``cms-<stage>-storage-vehicle-certificates`` row (keyed on
``vehicleId``) and is re-read before every transition:

``fresh``      ``thingName`` = old VIN; no ``oldCertificateArn``; no ``pending*``.
``recorded``   ``thingName`` = old VIN; ``oldCertificateArn`` = ``certificateArn``.
``pending``    as ``recorded`` plus ``pendingCertificate*`` (a minted, not yet committed cert).
``committed``  ``thingName`` = new VIN; ``certificateArn`` = the new cert;
               ``oldCertificateArn`` = the cert being retired; no ``pending*``.

Transitions (each a conditional DynamoDB write, so a stale reader cannot apply one twice):

1. fresh → recorded: check the old binding (the old thing's only principal is the row's
   ``certificateArn``, and that certificate is attached to no other thing), then write
   ``oldCertificateArn``. Nothing else changes before the old certificate is on record.
2. recorded → pending: clear the old thing's ``vehicleId`` attribute, wait until the
   registry no longer lists it, run ``check_vehicleid_unique``, mint a certificate, and
   persist it at once as ``pending*``. A persist failure retires the just-minted cert.
   A re-run never mints while ``pending*`` exists.
3. pending → committed: provision the new thing (``post_mint_provision``: ``vehicleId``
   attribute, ``EXCLUSIVE_THING``, scoped + sim policies), verify it structurally AND with the IoT
   device-policy spec's ``TestAuthorization`` matrix (``iot_vin_binding_verify.verify_vehicle``),
   then commit the row (new material, ``thingName``/``vin`` = new VIN, ``policyName`` scoped,
   ``pending*`` removed) and read it back.
4. committed → done: verify the new binding again, then retire ``oldCertificateArn`` (share
   check first, detach from the old thing, detach policies, INACTIVE, delete) and delete the
   old thing once it has no principals.

Invariants (test-pinned)
------------------------
* The only certificate this module ever deactivates or deletes is the one recorded in
  ``oldCertificateArn`` (step 4), or the one it minted in the same call when persisting it
  failed (step 2). It refuses to retire the certificate the row names as live.
* Nothing is retired until the row is committed to a new certificate that passed both
  verifications.
* An unexpected certificate on the new thing, a shared old certificate, a cert row that does
  not match the old thing, or any unrecognised row state fails the vehicle with no write.
* Every describe/list helper raises on any error other than ``ResourceNotFoundException``.
* With ``apply=False`` only read operations are issued (and the caller's process guard
  enforces it).
* Results and messages never contain VINs, ARNs or key material; they use 8-hex digests.

Result contract: ``{RESULT_STATUS_KEY: ok | planned | failed, "state": <start state>,
"steps": {...}, "error": <redacted message, failed only>}``.

Caller: ``deployment/scripts/revin_non_mrd_meridian.py`` (phase ``iot``).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from botocore.exceptions import ClientError

# ── Path bootstrap for sibling modules ───────────────────────────────────────
_SCRIPTS_DIR = os.path.abspath(os.path.dirname(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPTS_DIR, "..", ".."))
_HANDLER_DIR = os.path.join(_REPO_ROOT, "modules", "cms_ui", "source", "handlers", "main_api")
for _p in (_SCRIPTS_DIR, _HANDLER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from iot_device_policy import (  # noqa: E402
    LEGACY_POLICY_NAME,
    SCOPED_POLICY_NAME,
    SIM_POLICY_NAME,
    check_vehicleid_unique,
    collect_pages,
    list_things_with_vehicle_id,
    post_mint_provision,
    render_device_policy,
    render_sim_policy,
    validate_thing_type_name,
)
import iot_vin_binding_verify as _vbv  # noqa: E402
import readonly_guard  # noqa: E402

# ---------------------------------------------------------------------------
# Result contract (the orchestrator imports these)
# ---------------------------------------------------------------------------

RESULT_STATUS_KEY = "status"
RESULT_STATUS_OK = "ok"
RESULT_STATUS_PLANNED = "planned"
RESULT_STATUS_FAILED = "failed"

STATE_FRESH = "fresh"
STATE_RECORDED = "recorded"
STATE_PENDING = "pending"
STATE_COMMITTED = "committed"

_ALLOWED_STAGES = frozenset({"staging"})
_PENDING_ATTRS = (
    "pendingCertificateArn", "pendingCertificateId", "pendingCertificatePem",
    "pendingPrivateKey", "pendingPublicKey",
)
_MARKER_MAX_PAGES = 100
_REGISTRY_WAIT_S = 60.0
_DETACH_WAIT_S = 30.0


class RemintRefused(RuntimeError):
    """A precondition failed; the vehicle is left exactly as it was found."""


def _cert_table(stage: str) -> str:
    return f"cms-{stage}-storage-vehicle-certificates"


def digest(s: Optional[str]) -> str:
    """First 8 hex chars of SHA-256(s); used instead of VINs, ARNs and ids in output."""
    return hashlib.sha256((s or "").encode()).hexdigest()[:8]


_ARN_RE = re.compile(r"arn:aws[a-z-]*:[a-z0-9-]+:[^\s'\",)]+")
_HEX64_RE = re.compile(r"\b[0-9a-f]{64}\b")


def _redact(msg: str, secrets: list[str]) -> str:
    """Replace VINs/ids with digests and drop ARNs (any service) and certificate ids from a message."""
    for s in sorted({x for x in secrets if x}, key=len, reverse=True):
        msg = msg.replace(s, f"<{digest(s)}>")
    msg = _ARN_RE.sub("<arn>", msg)
    return _HEX64_RE.sub("<cert-id>", msg)


def _code(exc: BaseException) -> str:
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        return str(resp.get("Error", {}).get("Code", ""))
    return ""


def _cert_id(cert_arn: str) -> str:
    if ":cert/" not in cert_arn:
        raise RemintRefused("certificate ARN without ':cert/'")
    return cert_arn.split(":cert/", 1)[1]


def _s(row: dict, name: str) -> Optional[str]:
    v = row.get(name)
    if isinstance(v, dict) and isinstance(v.get("S"), str) and v["S"] != "":
        return v["S"]
    return None


# ---------------------------------------------------------------------------
# Read helpers — raise on anything but ResourceNotFound (fail closed)
# ---------------------------------------------------------------------------

def _describe_thing(iot, name: str) -> Optional[dict]:
    try:
        return iot.describe_thing(thingName=name)
    except ClientError as exc:
        if _code(exc) == "ResourceNotFoundException":
            return None
        raise


def _thing_vehicle_id(thing: Optional[dict]) -> Optional[str]:
    if not thing:
        return None
    v = (thing.get("attributes") or {}).get("vehicleId")
    return v or None


def _principals(iot, thing_name: str) -> list[dict]:
    """[{principal, thingPrincipalType}] for an existing thing (all pages)."""
    return collect_pages(iot.list_thing_principals_v2, "thingPrincipalObjects", thingName=thing_name)


def _cert_status(iot, cert_arn: str) -> Optional[str]:
    try:
        d = iot.describe_certificate(certificateId=_cert_id(cert_arn))
    except ClientError as exc:
        if _code(exc) == "ResourceNotFoundException":
            return None
        raise
    status = d.get("certificateDescription", {}).get("status")
    if not isinstance(status, str):
        raise RemintRefused("describe_certificate returned no status")
    return status


def _cert_things(iot, cert_arn: str) -> list[str]:
    return collect_pages(iot.list_principal_things, "things", principal=cert_arn)


def _cert_policies(iot, cert_arn: str) -> list[str]:
    """Policy names attached to a certificate (``marker`` paging, bounded)."""
    names: list[str] = []
    seen: set[str] = set()
    kw: dict[str, Any] = {"target": cert_arn, "pageSize": 100}
    for _ in range(_MARKER_MAX_PAGES):
        resp = iot.list_attached_policies(**kw)
        page = resp.get("policies", [])
        if not isinstance(page, list):
            raise RemintRefused("list_attached_policies returned a non-list")
        names.extend(p["policyName"] for p in page)
        marker = resp.get("nextMarker")
        if not marker:
            return names
        if not isinstance(marker, str) or marker in seen:
            raise RemintRefused("list_attached_policies returned an unusable marker")
        seen.add(marker)
        kw["marker"] = marker
    raise RemintRefused("list_attached_policies ran past its page cap")


def _model_thing_type(ddb, stage: str, vehicle_id: str) -> str:
    """The vehicle's model thing type (SDV OTA D4): its registry row's ``modelManifestName``.

    Raises ``RemintRefused`` when the row or the name is missing or not a valid type name.
    """
    item = ddb.get_item(
        TableName=f"cms-{stage}-storage-vehicles",
        Key={"vehicleId": {"S": vehicle_id}},
        ConsistentRead=True,
        ProjectionExpression="modelManifestName",
    ).get("Item") or {}
    try:
        return validate_thing_type_name((item.get("modelManifestName") or {}).get("S"))
    except ValueError as exc:
        raise RemintRefused(f"vehicle has no usable model thing type: {exc}") from exc


def _read_row(ddb, stage: str, vehicle_id: str) -> dict:
    return ddb.get_item(
        TableName=_cert_table(stage),
        Key={"vehicleId": {"S": vehicle_id}},
        ConsistentRead=True,
    ).get("Item") or {}


def classify(row: dict, *, old_vin: str, new_vin: str) -> str:
    """Return the state of a cert row, or raise ``RemintRefused`` for an unknown shape."""
    if not row:
        raise RemintRefused("no vehicle-certificates row for this vehicleId")
    tn = _s(row, "thingName")
    live = _s(row, "certificateArn")
    rec = _s(row, "oldCertificateArn")
    pend = _s(row, "pendingCertificateArn")
    pend_id = _s(row, "pendingCertificateId")
    if not live:
        raise RemintRefused("cert row has no certificateArn")
    if "oldCertificateArn" in row and rec is None:
        raise RemintRefused("cert row has an empty oldCertificateArn")
    if tn == old_vin:
        if _s(row, "vin") not in (None, old_vin):
            raise RemintRefused("cert row vin does not match its thingName")
        if pend or pend_id:
            if not (pend and pend_id and rec == live):
                raise RemintRefused("pending cert without a matching recorded old cert")
            return STATE_PENDING
        if rec is None:
            return STATE_FRESH
        if rec == live:
            return STATE_RECORDED
        raise RemintRefused("recorded old cert differs from the live cert on an unmigrated row")
    if tn == new_vin:
        if pend or pend_id:
            raise RemintRefused("committed row still carries pending cert attributes")
        if not rec or rec == live:
            raise RemintRefused("committed row has no distinct recorded old cert")
        if _s(row, "vin") != new_vin:
            raise RemintRefused("committed row vin is not the new VIN")
        return STATE_COMMITTED
    raise RemintRefused("cert row thingName is neither the old nor the new VIN")


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def check_policy_current(iot, stage: str) -> None:
    """Refuse if either live CMS device policy differs from the one this code renders.

    ``post_mint_provision`` republishes the shared ``CMS-Vehicle-IoT-Policy-Scoped`` and
    ``CMS-Vehicle-IoT-Policy-Sim`` on any drift, which would change the policy for every
    vehicle, not just the one being moved.
    """
    norm = lambda d: json.dumps(d, sort_keys=True, separators=(",", ":"))  # noqa: E731
    for name, label, render in ((SCOPED_POLICY_NAME, "scoped", render_device_policy),
                                (SIM_POLICY_NAME, "sim", render_sim_policy)):
        try:
            live = iot.get_policy(policyName=name)
        except ClientError as exc:
            if _code(exc) == "ResourceNotFoundException":
                raise RemintRefused(f"{label} policy does not exist") from None
            raise
        if norm(json.loads(live["policyDocument"])) != norm(render(stage)):
            raise RemintRefused(f"live {label} policy differs from the rendered one; "
                                "provisioning would republish it for every vehicle")


def check_old_binding(iot, *, old_vin: str, live_arn: str) -> None:
    """The old thing exists, its only principal is ``live_arn``, and that cert is on no other thing."""
    thing = _describe_thing(iot, old_vin)
    if thing is None:
        raise RemintRefused("old thing does not exist")
    principals = [p.get("principal") for p in _principals(iot, old_vin)]
    if principals != [live_arn]:
        raise RemintRefused(
            f"old thing principals ({len(principals)}) are not exactly the cert row's certificate"
        )
    holders = _cert_things(iot, live_arn)
    if sorted(holders) != [old_vin]:
        raise RemintRefused("old certificate is attached to another thing")


def check_new_binding(iot, *, new_vin: str, vehicle_id: str, cert_arn: str) -> dict:
    """Structural checks of the new thing. Returns a dict of booleans plus ``ok``."""
    thing = _describe_thing(iot, new_vin)
    out: dict[str, Any] = {"thing_exists": thing is not None}
    if thing is None:
        out["ok"] = False
        return out
    out["vehicleid_attr"] = _thing_vehicle_id(thing) == vehicle_id
    principals = _principals(iot, new_vin)
    out["single_exclusive_principal"] = (
        len(principals) == 1
        and principals[0].get("principal") == cert_arn
        and principals[0].get("thingPrincipalType") == "EXCLUSIVE_THING"
    )
    out["cert_active"] = _cert_status(iot, cert_arn) == "ACTIVE"
    # Exactly the two CMS device policies (the key is stored, so the sim one too).
    out["only_scoped_policy"] = (
        sorted(_cert_policies(iot, cert_arn)) == sorted([SCOPED_POLICY_NAME, SIM_POLICY_NAME])
    )
    holders = [t.get("thingName") for t in list_things_with_vehicle_id(iot, vehicle_id)]
    out["vehicleid_unique"] = holders == [new_vin]
    out["ok"] = all(v for k, v in out.items() if k != "ok")
    return out


def authorization_verify(iot, *, stage: str, verify_ctx: dict, thing_name: str,
                         vehicle_id: str, cert_arn: str) -> dict:
    """The IoT device-policy spec's TestAuthorization matrix (read-only API).

    The legacy broad policy is skipped only if it is attached: TestAuthorization rejects a
    ``policyNamesToSkip`` entry that is not attached to the principal (found by the
    2026-10-02 staging dry run, after the device-policy cutover detached it everywhere).
    """
    ref = verify_ctx["ref_vehicle"]
    attached = _cert_policies(iot, cert_arn)
    skip = [p for p in attached if p == LEGACY_POLICY_NAME]
    res = _vbv.verify_vehicle(
        iot,
        stage,
        verify_ctx["region"],
        verify_ctx["account"],
        _vbv.Vehicle(thing_name, vehicle_id),
        _vbv.Vehicle(ref[0], ref[1]),
        cert_arn,
        skip,
        # The -sim Connect rows expect what the attached set should give: ALLOWED with
        # the sim policy, DENIED without it (a scoped policy granting them fails here).
        sim_clients=SIM_POLICY_NAME in attached,
    )
    mismatched = sum(1 for r in res.get("rows", []) if r["decision"] != r["expected"])
    return {"passed": bool(res.get("passed")), "rows": len(res.get("rows", [])),
            "mismatched": mismatched, "error": bool(res.get("error"))}


def _wait_until(pred: Callable[[], bool], timeout_s: float, sleep: Callable[[float], None]) -> bool:
    waited = 0.0
    while True:
        if pred():
            return True
        if waited >= timeout_s:
            return False
        sleep(2.0)
        waited += 2.0


# ---------------------------------------------------------------------------
# Mutations (apply only)
# ---------------------------------------------------------------------------

def _retire_cert(iot, cert_arn: str, *, own_thing: Optional[str], live_arn: Optional[str],
                 sleep: Callable[[float], None], steps: dict, label: str) -> None:
    """Retire one certificate. Refuses the live one and any cert held by another thing."""
    if live_arn is not None and cert_arn == live_arn:
        raise RemintRefused("refusing to retire the certificate the row names as live")
    status = _cert_status(iot, cert_arn)
    if status is None:
        steps[label] = "absent"
        return
    holders = _cert_things(iot, cert_arn)
    if any(t != own_thing for t in holders):
        raise RemintRefused("certificate to retire is attached to another thing; nothing changed")
    if own_thing is not None and own_thing in holders:
        iot.detach_thing_principal(thingName=own_thing, principal=cert_arn)
        if not _wait_until(lambda: not _cert_things(iot, cert_arn), _DETACH_WAIT_S, sleep):
            raise RemintRefused("certificate still attached after detach; re-run to finish")
    for name in _cert_policies(iot, cert_arn):
        iot.detach_policy(policyName=name, target=cert_arn)
    if status == "ACTIVE":
        iot.update_certificate(certificateId=_cert_id(cert_arn), newStatus="INACTIVE")
    iot.delete_certificate(certificateId=_cert_id(cert_arn), forceDelete=False)
    steps[label] = "retired"


def _record_old(ddb, stage: str, vehicle_id: str, *, old_vin: str, live_arn: str) -> None:
    ddb.update_item(
        TableName=_cert_table(stage),
        Key={"vehicleId": {"S": vehicle_id}},
        UpdateExpression="SET oldCertificateArn = :live",
        ConditionExpression=(
            "attribute_not_exists(oldCertificateArn) AND certificateArn = :live "
            "AND thingName = :old"
        ),
        ExpressionAttributeValues={":live": {"S": live_arn}, ":old": {"S": old_vin}},
    )


def _persist_pending(ddb, stage: str, vehicle_id: str, *, live_arn: str, mat: dict) -> None:
    ddb.update_item(
        TableName=_cert_table(stage),
        Key={"vehicleId": {"S": vehicle_id}},
        UpdateExpression=(
            "SET pendingCertificateArn = :a, pendingCertificateId = :i, "
            "pendingCertificatePem = :p, pendingPrivateKey = :k, pendingPublicKey = :u"
        ),
        ConditionExpression=(
            "attribute_not_exists(pendingCertificateId) AND certificateArn = :live "
            "AND oldCertificateArn = :live"
        ),
        ExpressionAttributeValues={
            ":a": {"S": mat["certificateArn"]}, ":i": {"S": mat["certificateId"]},
            ":p": {"S": mat["certificatePem"]}, ":k": {"S": mat["privateKey"]},
            ":u": {"S": mat["publicKey"]}, ":live": {"S": live_arn},
        },
    )


def _commit(ddb, stage: str, vehicle_id: str, *, row: dict, new_vin: str, old_vin: str) -> None:
    for name in _PENDING_ATTRS:
        if not _s(row, name):
            raise RemintRefused("pending row is missing certificate material")
    now = datetime.now(tz=timezone.utc).isoformat()
    ddb.update_item(
        TableName=_cert_table(stage),
        Key={"vehicleId": {"S": vehicle_id}},
        UpdateExpression=(
            "SET thingName = :tn, #v = :tn, certificatePem = :p, privateKey = :k, "
            "publicKey = :u, certificateArn = :a, certificateId = :i, policyName = :pol, "
            "#s = :active, updatedAt = :ts "
            "REMOVE pendingCertificateArn, pendingCertificateId, pendingCertificatePem, "
            "pendingPrivateKey, pendingPublicKey"
        ),
        ConditionExpression=(
            "pendingCertificateId = :i AND thingName = :old AND oldCertificateArn = certificateArn"
        ),
        ExpressionAttributeNames={"#v": "vin", "#s": "status"},
        ExpressionAttributeValues={
            ":tn": {"S": new_vin}, ":old": {"S": old_vin},
            ":p": row["pendingCertificatePem"], ":k": row["pendingPrivateKey"],
            ":u": row["pendingPublicKey"], ":a": row["pendingCertificateArn"],
            ":i": row["pendingCertificateId"], ":pol": {"S": SCOPED_POLICY_NAME},
            ":active": {"S": "ACTIVE"}, ":ts": {"S": now},
        },
    )


def _clear_old_attr(iot, *, old_vin: str, vehicle_id: str, sleep, steps: dict) -> None:
    old = _describe_thing(iot, old_vin)
    attr = _thing_vehicle_id(old)
    if attr is None:
        steps["clear_old_vehicleid"] = "not set"
    elif attr != vehicle_id:
        raise RemintRefused("old thing carries a different vehicleId attribute")
    else:
        iot.update_thing(thingName=old_vin,
                         attributePayload={"attributes": {"vehicleId": ""}, "merge": True})
        steps["clear_old_vehicleid"] = "cleared"
    ok = _wait_until(
        lambda: old_vin not in [t.get("thingName") for t in list_things_with_vehicle_id(iot, vehicle_id)],
        _REGISTRY_WAIT_S, sleep,
    )
    if not ok:
        raise RemintRefused("registry still lists the old thing under this vehicleId; re-run")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def remint_vehicle(
    iot,
    ddb,
    *,
    stage: str,
    vehicle_id: str,
    old_vin: str,
    new_vin: str,
    apply: bool,
    verify_ctx: Optional[dict] = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Drive one DEM vehicle from its current state to ``done`` (apply) or plan it (dry run).

    ``iot`` / ``ddb`` are low-level boto3 clients. ``verify_ctx`` =
    ``{"region", "account", "ref_vehicle": (thing_name, vehicle_id)}`` is required with
    ``apply=True`` (the TestAuthorization matrix gates the commit and the retire); in a dry
    run it is optional and, if given, the old binding is checked with the same matrix.
    """
    if stage not in _ALLOWED_STAGES:
        raise ValueError(f"stage {stage!r} is not allowed")
    if old_vin == new_vin:
        raise ValueError("old and new thing names are the same")
    if apply and not verify_ctx:
        raise ValueError("apply requires verify_ctx for the TestAuthorization check")

    steps: dict[str, Any] = {}
    secrets = [old_vin, new_vin, vehicle_id]
    state0 = "unknown"
    if not apply:
        # Defence in depth under the caller's process guard: these two clients refuse writes.
        for client in (iot, ddb):
            if hasattr(client, "meta") and hasattr(client.meta, "events"):
                readonly_guard.install_on_client(client)
    try:
        row = _read_row(ddb, stage, vehicle_id)
        state0 = classify(row, old_vin=old_vin, new_vin=new_vin)
        if not apply:
            _plan(iot, row, state0, stage=stage, vehicle_id=vehicle_id, old_vin=old_vin,
                  new_vin=new_vin, verify_ctx=verify_ctx, steps=steps)
            return {RESULT_STATUS_KEY: RESULT_STATUS_PLANNED, "state": state0, "steps": steps}

        if state0 != STATE_COMMITTED:
            check_policy_current(iot, stage)  # before the first write for this vehicle
            _model_thing_type(ddb, stage, vehicle_id)  # SDV OTA D4: refuse before any write
        state = state0
        for _ in range(6):
            row = _read_row(ddb, stage, vehicle_id)
            state = classify(row, old_vin=old_vin, new_vin=new_vin)
            live = _s(row, "certificateArn")
            if state == STATE_FRESH:
                check_old_binding(iot, old_vin=old_vin, live_arn=live)
                _record_old(ddb, stage, vehicle_id, old_vin=old_vin, live_arn=live)
                steps["record_old_cert"] = "done"
            elif state == STATE_RECORDED:
                _mint(iot, ddb, stage=stage, vehicle_id=vehicle_id, old_vin=old_vin,
                      new_vin=new_vin, live_arn=live, sleep=sleep, steps=steps)
            elif state == STATE_PENDING:
                _provision_verify_commit(iot, ddb, row, stage=stage, vehicle_id=vehicle_id,
                                         old_vin=old_vin, new_vin=new_vin,
                                         verify_ctx=verify_ctx, sleep=sleep, steps=steps)
            elif state == STATE_COMMITTED:
                _verify_and_retire(iot, row, stage=stage, vehicle_id=vehicle_id,
                                   old_vin=old_vin, new_vin=new_vin, verify_ctx=verify_ctx,
                                   sleep=sleep, steps=steps)
                return {RESULT_STATUS_KEY: RESULT_STATUS_OK, "state": state0, "steps": steps}
        raise RemintRefused("state machine did not converge")
    except Exception as exc:  # noqa: BLE001 — reported per vehicle, redacted
        return {
            RESULT_STATUS_KEY: RESULT_STATUS_FAILED,
            "state": state0,
            "steps": steps,
            "error": f"{type(exc).__name__}: {_redact(str(exc), secrets)}",
        }


def _mint(iot, ddb, *, stage, vehicle_id, old_vin, new_vin, live_arn, sleep, steps) -> None:
    _clear_old_attr(iot, old_vin=old_vin, vehicle_id=vehicle_id, sleep=sleep, steps=steps)
    check_vehicleid_unique(iot, vehicle_id, new_vin)
    new_thing = _describe_thing(iot, new_vin)
    if new_thing is not None and _principals(iot, new_vin):
        raise RemintRefused("new thing already has a certificate the row does not know about")
    resp = iot.create_keys_and_certificate(setAsActive=True)
    mat = {
        "certificateArn": resp["certificateArn"],
        "certificateId": resp["certificateId"],
        "certificatePem": resp["certificatePem"],
        "privateKey": resp["keyPair"]["PrivateKey"],
        "publicKey": resp["keyPair"]["PublicKey"],
    }
    try:
        _persist_pending(ddb, stage, vehicle_id, live_arn=live_arn, mat=mat)
    except Exception:
        # The minted cert is attached to nothing; retire it so no unrecorded cert stays ACTIVE.
        steps["mint"] = "minted, persist failed"
        try:
            _retire_cert(iot, mat["certificateArn"], own_thing=None, live_arn=live_arn,
                         sleep=sleep, steps=steps, label="retire_unpersisted_cert")
        except Exception as retire_exc:
            # Nothing records this certificate, so a re-run cannot find it: name it (by digest)
            # in the phase record for the operator to retire by hand.
            steps["orphan_certificate"] = digest(mat["certificateId"])
            raise RemintRefused(
                f"minted certificate <{digest(mat['certificateId'])}> could not be recorded or "
                f"retired ({_code(retire_exc)}); it is ACTIVE with no thing and no policy: "
                "deactivate and delete it by hand") from retire_exc
        raise
    steps["mint"] = "done"


def _provision_verify_commit(iot, ddb, row, *, stage, vehicle_id, old_vin, new_vin,
                             verify_ctx, sleep, steps) -> None:
    pend = _s(row, "pendingCertificateArn")
    if _thing_vehicle_id(_describe_thing(iot, old_vin)) is not None:
        _clear_old_attr(iot, old_vin=old_vin, vehicle_id=vehicle_id, sleep=sleep, steps=steps)
    if _describe_thing(iot, new_vin) is not None:
        others = [p.get("principal") for p in _principals(iot, new_vin) if p.get("principal") != pend]
        if others:
            raise RemintRefused("new thing holds a certificate other than the pending one")
    binding = check_new_binding(iot, new_vin=new_vin, vehicle_id=vehicle_id, cert_arn=pend)
    if not binding["ok"]:
        check_policy_current(iot, stage)
        # The pending key is stored on the row for the car's simulators.
        post_mint_provision(iot, stage, new_vin, vehicle_id, pend,
                            thing_type_name=_model_thing_type(ddb, stage, vehicle_id),
                            sim_clients=True)
        steps["provision"] = "done"
        # The thing registry index is eventually consistent; poll before judging.
        latest: dict = {}

        def _bound() -> bool:
            latest.update(check_new_binding(iot, new_vin=new_vin, vehicle_id=vehicle_id,
                                            cert_arn=pend))
            return bool(latest["ok"])

        _wait_until(_bound, _REGISTRY_WAIT_S, sleep)
        binding = dict(latest)
    else:
        steps["provision"] = "already provisioned"
    steps["verify_structural"] = binding
    if not binding["ok"]:
        raise RemintRefused("new binding failed structural verification")
    auth = authorization_verify(iot, stage=stage, verify_ctx=verify_ctx, thing_name=new_vin,
                                vehicle_id=vehicle_id, cert_arn=pend)
    steps["verify_authorization"] = auth
    if not auth["passed"]:
        raise RemintRefused("new binding failed the TestAuthorization matrix")
    _commit(ddb, stage, vehicle_id, row=row, new_vin=new_vin, old_vin=old_vin)
    back = _read_row(ddb, stage, vehicle_id)
    if (_s(back, "certificateArn") != pend or _s(back, "thingName") != new_vin
            or any(n in back for n in _PENDING_ATTRS)):
        raise RemintRefused("cert row readback does not show the committed certificate")
    steps["commit"] = "done"


def _verify_and_retire(iot, row, *, stage, vehicle_id, old_vin, new_vin, verify_ctx,
                       sleep, steps) -> None:
    live = _s(row, "certificateArn")
    rec = _s(row, "oldCertificateArn")
    binding = check_new_binding(iot, new_vin=new_vin, vehicle_id=vehicle_id, cert_arn=live)
    steps["verify_structural_before_retire"] = binding
    if not binding["ok"]:
        raise RemintRefused("committed binding no longer verifies; old certificate kept")
    auth = authorization_verify(iot, stage=stage, verify_ctx=verify_ctx, thing_name=new_vin,
                                vehicle_id=vehicle_id, cert_arn=live)
    steps["verify_authorization_before_retire"] = auth
    if not auth["passed"]:
        raise RemintRefused("committed binding failed TestAuthorization; old certificate kept")
    _retire_cert(iot, rec, own_thing=old_vin, live_arn=live, sleep=sleep, steps=steps,
                 label="retire_old_cert")
    old = _describe_thing(iot, old_vin)
    if old is None:
        steps["delete_old_thing"] = "absent"
        return
    if _principals(iot, old_vin):
        raise RemintRefused("old thing still has principals; not deleted")
    iot.delete_thing(thingName=old_vin)
    steps["delete_old_thing"] = "deleted"


def _plan(iot, row, state, *, stage, vehicle_id, old_vin, new_vin, verify_ctx, steps) -> None:
    """Read-only checks for a dry run; raises ``RemintRefused`` where apply would refuse."""
    live = _s(row, "certificateArn")
    steps["start_state"] = state
    if state in (STATE_FRESH, STATE_RECORDED, STATE_PENDING):
        check_policy_current(iot, stage)
        steps["scoped_policy"] = "current"
    if state in (STATE_FRESH, STATE_RECORDED):
        check_old_binding(iot, old_vin=old_vin, live_arn=live)
        steps["old_binding"] = "ok"
        holders = [t.get("thingName") for t in list_things_with_vehicle_id(iot, vehicle_id)]
        if any(h not in (old_vin, new_vin) for h in holders):
            raise RemintRefused("another thing carries this vehicleId")
        new_thing = _describe_thing(iot, new_vin)
        if new_thing is not None and _principals(iot, new_vin):
            raise RemintRefused("new thing already has a certificate the row does not know about")
        if verify_ctx:
            steps["old_binding_authorization"] = authorization_verify(
                iot, stage=stage, verify_ctx=verify_ctx, thing_name=old_vin,
                vehicle_id=vehicle_id, cert_arn=live)
        steps["would"] = ["record old cert" if state == STATE_FRESH else None,
                          "clear old vehicleId attr", "mint", "provision + verify + commit",
                          "retire old cert + thing"]
        steps["would"] = [s for s in steps["would"] if s]
    elif state == STATE_PENDING:
        steps["would"] = ["provision + verify + commit", "retire old cert + thing"]
    else:
        binding = check_new_binding(iot, new_vin=new_vin, vehicle_id=vehicle_id, cert_arn=live)
        steps["new_binding"] = binding
        old_status = _cert_status(iot, _s(row, "oldCertificateArn"))
        steps["would"] = (["retire old cert"] if old_status else []) + (
            ["delete old thing"] if _describe_thing(iot, old_vin) else [])
