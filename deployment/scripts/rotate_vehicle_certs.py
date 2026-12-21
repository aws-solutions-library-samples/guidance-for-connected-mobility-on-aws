#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Rotate vehicle IoT certificates and Secrets Manager secrets.

Spec: `.kiro/specs/2026-10-03-cms-iot-key-delivery/spec.md` § D6.

Four phases (run in order, each needing the user's go-ahead per spec § Constraints):

  plan    Read-only.  Builds and reports the rotation scope: every certificate a table
          row names, plus any other ACTIVE certificate attached to a row's thing, plus
          any ACTIVE certificate targeted by CMS vehicle policies.  Reports vehicles
          that are out-of-sync, have plaintext, or have pending* fields (refused, not
          rotated).

  rotate  For each in-scope vehicle (one at a time):
            1. Record rotationOldCertificateArn in the DDB row (conditional on
               certificateId unchanged — re-run safe).
            2. Mint a new certificate; write a new AWSCURRENT secret version.
            3. Call post_mint_provision (same thing, EXCLUSIVE_THING, scoped + sim policies).
            4. Update the row (certificateId, certificateArn, certSecretCertificateId),
               conditional on rotationOldCertificateArn matching — re-run safe.
            5. Check the new certificate holds exactly the scoped and sim policies, then verify
               with iot_vin_binding_verify.verify_vehicle (TestAuthorization, nothing
               skipped, so the device's real policy set is what gets evaluated).
            6. Restart the vehicle's agent (step described below).
          Rows that are out-of-sync, have plaintext, or have pending* are refused.

  retire  Detach and set INACTIVE:
            a. The certificate named in rotationOldCertificateArn for each rotated row.
            b. Any superseded ACTIVE certificate from the plan's scope.
          Never retires the certificate currently named in the row as live.
          Skips any superseded cert that is still attached to more than one thing
          (share check).

  delete  Delete INACTIVE retired certificates (those whose ARN was in
          rotationOldCertificateArn and have since been set INACTIVE by retire).
          Refuses any certificate that is not INACTIVE. When every certificate a
          row's rotation retired is deleted (or already gone), removes the row's
          rotationOldCertificateArn, rotationVerifiedAt and retiredSupersededArns,
          conditional on the row still naming the same old and live certificates,
          so the next rotation sees the row as fresh.

Row attributes and revin_iot.py:
  Rotation keeps its own attributes, ``rotationOldCertificateArn`` and
  ``rotationVerifiedAt``. ``oldCertificateArn`` belongs to ``revin_iot.py``, which leaves
  it set when a re-VIN finishes; rotation never writes it. It reads it only to classify
  a row (``_rotation_state``):
    - names a certificate that no longer exists → a finished re-VIN; rotate as fresh and
      leave the attribute alone;
    - names a certificate still attached to the row's thing and different from the live
      one → a rotation started by an earlier version of this script (which used
      ``oldCertificateArn``); adopt it: move it to ``rotationOldCertificateArn``, remove
      ``oldCertificateArn``, resume at step 5;
    - equals the live certificate, or names a certificate that still exists elsewhere →
      a re-VIN in progress; refuse the row.

Agent restart (step 6 of rotate):
  Uses the in-process ``simulation_lambda._agent_start({"vin": vin, "vehicleId": vid})``
  path — the same path that ``fwe_host_refresh.py`` uses for daily restarts.  This path:
  - Calls the function directly without going through API Gateway, so no Cognito
    authorizer claims need to be supplied or spoofed.
  - Is the only existing operator path that restarts a single vehicle's agent.  The HTTP
    ``POST /agent/start`` route requires a Cognito-authorised principal with
    ``platform-admin`` group membership (or fleet scope) extracted from
    ``requestContext.authorizer.claims``; the rotation script has no such session.
  - Requires the script to run in an environment where ``simulation_lambda.py`` and its
    Lambda-layer dependencies (boto3, botocore) are on ``sys.path`` — i.e. inside the
    Lambda runtime or with the Lambda's environment variables set.  When run from a
    developer machine, set the env vars that ``simulation_lambda.py`` reads (ECS_CLUSTER,
    STAGE, TASK_DEF, …) and ensure ``services/simulation/lambda/`` is on PYTHONPATH.
  Source: docs/tech.md § "ADDENDUM 2026-10-03 — IoT key delivery" item 8 and
  ``services/simulation/lambda/fwe_host_refresh.py`` ``_restart()`` function.

Usage:
    python3 rotate_vehicle_certs.py \\
        --stage staging \\
        --phase plan|rotate|retire|delete \\
        [--apply --account-id <ACCOUNT_ID>]

Exit codes:
    0  — success
    1  — one or more vehicles failed (written to stderr)
    2  — argument error, account-id mismatch, or precondition failure
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from typing import Any

import boto3
from botocore.exceptions import ClientError

# ── Path bootstrap: import from the main_api handler directory ──────────────
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_HANDLER_DIR = os.path.join(
    _REPO_ROOT, "modules", "cms_ui", "source", "handlers", "main_api"
)
if _HANDLER_DIR not in sys.path:
    sys.path.insert(0, _HANDLER_DIR)

from iot_device_policy import post_mint_provision, validate_thing_type_name  # noqa: E402
from vehicle_cert_store import store_material as _vc_store_material  # noqa: E402

# ── Path bootstrap: iot_vin_binding_verify lives alongside this script ───────
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from iot_vin_binding_verify import verify_vehicle, Vehicle  # noqa: E402

# ── Constants ─────────────────────────────────────────────────────────────────

_REGION = "us-west-2"

# Rotation's own row attributes. ``oldCertificateArn`` is revin_iot.py's (module docstring).
_ROT_OLD_ATTR = "rotationOldCertificateArn"
_ROT_MARKER_ATTR = "rotationVerifiedAt"
_REVIN_OLD_ATTR = "oldCertificateArn"

# Rotation states (``_rotation_state``).
_ST_FRESH = "fresh"               # nothing in flight: mint (steps 1-6)
_ST_ADOPT = "in-flight-legacy"    # earlier script version's in-flight rotation: adopt, resume at 5
_ST_COMMITTED = "in-flight"       # new cert committed, not verified: resume at 5
_ST_DONE = "done"                 # verified; nothing to do

# Fields that hold key material and must not be present at rotation time.
_PLAINTEXT_FIELDS = ("certificatePem", "privateKey")

# Fields that signal a re-mint is in progress; never touch these rows.
_PENDING_FIELDS = ("pendingCertificatePem", "pendingPrivateKey")

# The two CMS device policies a rotated certificate holds: the scoped one, and the sim
# one (CMS stores the key for the car's simulators; issue
# 2026-12-17-device-policy-sim-client-ids-any-cert).
_SCOPED_POLICY = "CMS-Vehicle-IoT-Policy-Scoped"
_SIM_POLICY = "CMS-Vehicle-IoT-Policy-Sim"
_DEVICE_POLICIES = sorted([_SCOPED_POLICY, _SIM_POLICY])

# CMS vehicle IoT policies whose ACTIVE certificate targets define the scope.
_CMS_VEHICLE_POLICIES = (
    "CMS-Vehicle-IoT-Policy",
    "CMS-Vehicle-IoT-Policy-Scoped",
    "CMS-Vehicle-IoT-Policy-Sim",
    "cms-device-policy",
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _ddb_str(val: Any) -> str:
    if isinstance(val, dict) and "S" in val:
        return val["S"]
    return str(val) if val is not None else ""


def _row_from_ddb(item: dict) -> dict:
    return {k: _ddb_str(v) for k, v in item.items()}


def _scan_all(ddb, table_name: str) -> list[dict]:
    rows = []
    kw: dict = {"TableName": table_name}
    while True:
        resp = ddb.scan(**kw)
        for item in resp.get("Items", []):
            rows.append(_row_from_ddb(item))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kw["ExclusiveStartKey"] = lek
    return rows


def _has_plaintext(row: dict) -> bool:
    return any(row.get(f) for f in _PLAINTEXT_FIELDS)


def _has_pending(row: dict) -> bool:
    return any(row.get(f) for f in _PENDING_FIELDS)


def _is_out_of_sync(row: dict) -> bool:
    return bool(row.get("certSecretArn")) and (
        row.get("certSecretCertificateId") != row.get("certificateId")
    )


def _row_refused(row: dict) -> str | None:
    """Return a reason string if the row must be skipped, else None."""
    if _has_plaintext(row):
        return "plaintext_fields_present"
    if _has_pending(row):
        return "pending_fields_present"
    if _is_out_of_sync(row):
        return "out_of_sync"
    return None


def _get_cert_id_from_arn(cert_arn: str) -> str:
    """Extract the certificate ID from an ARN: arn:aws:iot:…:cert/<id>"""
    return cert_arn.split("/")[-1] if "/" in cert_arn else cert_arn


def _collect_policy_targets(iot, policy_name: str) -> list[str]:
    """Return ACTIVE certificate ARNs attached to a policy. Paginates fully."""
    targets: list[str] = []
    try:
        kw: dict = {"policyName": policy_name}
        while True:
            resp = iot.list_targets_for_policy(**kw)
            targets.extend(t for t in resp.get("targets", []) if "cert/" in t)
            next_marker = resp.get("nextMarker")
            if not next_marker:
                break
            kw["marker"] = next_marker
        return targets
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("ResourceNotFoundException", "NoSuchEntityException"):
            return []
        raise


def _list_thing_principals(iot, thing_name: str) -> list[str]:
    """Return all certificate ARNs attached to a thing."""
    try:
        resp = iot.list_thing_principals(thingName=thing_name)
        return resp.get("principals", [])
    except ClientError:
        return []


def _list_principal_things(iot, cert_arn: str) -> list[str]:
    """Return all thing names that have this certificate attached."""
    try:
        resp = iot.list_principal_things(principal=cert_arn)
        return resp.get("things", [])
    except ClientError:
        return []


def _cert_status_or_none(iot, cert_id: str) -> str | None:
    """Return the certificate's status, or None if it does not exist. Raises on any other
    error: a guessed "missing" would let rotate mint over a re-VIN still in progress."""
    try:
        resp = iot.describe_certificate(certificateId=cert_id)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ResourceNotFoundException":
            return None
        raise
    return resp.get("certificateDescription", {}).get("status", "UNKNOWN")


def _attached_policy_names(iot, cert_arn: str) -> list[str]:
    """Every policy attached to the certificate (all pages). Raises on error or on a
    repeated page marker (rather than looping)."""
    names: list[str] = []
    seen: set[str] = set()
    kw: dict = {"target": cert_arn}
    while True:
        resp = iot.list_attached_policies(**kw)
        names.extend(p["policyName"] for p in resp.get("policies", []))
        marker = resp.get("nextMarker")
        if not marker:
            return names
        if marker in seen:
            raise RuntimeError("list_attached_policies repeated a page marker")
        seen.add(marker)
        kw["marker"] = marker


def _rotation_state(iot, row: dict, thing_principals: list[str]) -> tuple[str | None, str | None]:
    """Classify a non-refused row: ``(state, None)`` or ``(None, refusal_reason)``.

    ``thing_principals`` are the certificate ARNs attached to the row's thing. See the
    module docstring ("Row attributes and revin_iot.py") for the rules.
    """
    live = row.get("certificateArn", "")
    rot_old = row.get(_ROT_OLD_ATTR, "")
    if rot_old and rot_old != live:
        return (_ST_DONE if row.get(_ROT_MARKER_ATTR) else _ST_COMMITTED), None
    revin_old = row.get(_REVIN_OLD_ATTR, "")
    if revin_old:
        if revin_old == live:
            return None, "revin_recorded_live_cert"
        if revin_old in thing_principals:
            if rot_old:
                return None, "rotation_and_legacy_old_cert_both_set"
            return _ST_ADOPT, None
        if _cert_status_or_none(iot, _get_cert_id_from_arn(revin_old)) is not None:
            return None, "revin_old_cert_still_exists"
        # A finished re-VIN: its recorded certificate is gone. Rotate as fresh.
    return _ST_FRESH, None


def _detach_cert_from_thing(iot, thing_name: str, cert_arn: str) -> None:
    """Detach a certificate from a thing. No-op if already detached."""
    try:
        iot.detach_thing_principal(thingName=thing_name, principal=cert_arn)
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code not in ("ResourceNotFoundException", "InvalidRequestException"):
            raise


def _detach_cert_from_all_policies(iot, cert_arn: str) -> None:
    """Detach a certificate from all of its policies."""
    try:
        resp = iot.list_attached_policies(target=cert_arn)
        for policy in resp.get("policies", []):
            try:
                iot.detach_principal_policy(
                    policyName=policy["policyName"], principal=cert_arn
                )
            except ClientError:
                pass
    except ClientError:
        pass


def _put_secret_version(sm, secret_arn: str, certificate_id: str,
                        certificate_pem: str, private_key: str) -> None:
    """Write a new AWSCURRENT version of the secret."""
    payload = json.dumps({
        "certificateId": certificate_id,
        "certificatePem": certificate_pem,
        "privateKey": private_key,
    }, separators=(",", ":"))
    sm.put_secret_value(SecretId=secret_arn, SecretString=payload)


def _restart_agent(vin: str, vehicle_id: str, stage: str) -> dict:
    """Restart the vehicle's FWE agent using the same in-process path as fwe_host_refresh.

    Imports simulation_lambda lazily so the rotation script can be imported even when
    the Lambda environment variables are not set (e.g. during unit tests).  Tests mock
    this function at 'rotate_vehicle_certs._restart_agent'.

    The in-process path is chosen because:
    - It calls _agent_start directly, bypassing the API Gateway authorizer that requires
      Cognito claims the rotation script cannot supply.
    - fwe_host_refresh.py uses the same path for daily restarts with no special creds.

    W3: ``stage`` is passed through (no default — caller must always supply it) and set
    on ``simulation_lambda.STAGE`` before ``_agent_start`` is called, so the restart uses
    the correct stage instead of defaulting to ``os.environ.get("DEPLOYMENT_STAGE", "dev")``.

    Out-of-bundle path setup: adds ``services/connectors/oem1`` (provides ``_lib``),
    ``services`` (provides ``_shared``), and ``services/simulation/lambda`` to sys.path,
    then seeds missing env vars from ``lambda:GetFunctionConfiguration`` on the simulation
    Lambda so module-level statements (CLUSTER, TASK_DEF, …) succeed outside the bundle.

    Returns the _agent_start response dict (has 'statusCode').
    """
    # ── sys.path: ensure _lib, _shared, and the Lambda source are importable ──
    _sim_lambda_dir = os.path.join(_REPO_ROOT, "services", "simulation", "lambda")
    _oem1_dir = os.path.join(_REPO_ROOT, "services", "connectors", "oem1")  # _lib
    _services_dir = os.path.join(_REPO_ROOT, "services")                    # _shared
    for _p in (_oem1_dir, _services_dir, _sim_lambda_dir):
        if _p not in sys.path:
            sys.path.insert(0, _p)

    # ── Env bootstrap: seed missing vars from the Lambda config (read-only) ──
    # Only needed on the first import; skipped if simulation_lambda is already cached in
    # sys.modules (e.g. during unit tests where a fake module was injected).
    if "simulation_lambda" not in sys.modules:
        try:
            _lam = boto3.client("lambda", region_name=_REGION)
            _cfg = _lam.get_function_configuration(
                FunctionName=f"cms-{stage}-simulation-api"
            )
            for _k, _v in _cfg.get("Environment", {}).get("Variables", {}).items():
                if _k not in os.environ:
                    os.environ[_k] = _v
        except Exception as _exc:
            print(
                f"  rotate: WARN: could not seed env from cms-{stage}-simulation-api: {_exc}",
                file=sys.stderr,
            )

    import simulation_lambda as sl  # noqa: E402 — lazy import; tested via mock
    sl.STAGE = stage  # W3: pass --stage through; simulation_lambda reads STAGE as a module var
    return sl._agent_start({"vin": vin, "vehicleId": vehicle_id})


def _restart_error_text(resp) -> str:
    """`: <error> (<reason>)` from an _agent_start answer, or "" if it carries none."""
    try:
        body = json.loads((resp or {}).get("body") or "{}")
    except (TypeError, ValueError, AttributeError):
        return ""
    if not isinstance(body, dict) or not body.get("error"):
        return ""
    reason = f" ({body['reason']})" if body.get("reason") else ""
    return f": {body['error']}{reason}"


def _agent_running(vin: str, stage: str) -> bool:
    """True if an FWE agent task is RUNNING for this VIN in the stage's simulation cluster.

    Read-only (`ecs:ListTasks` + `ecs:DescribeTasks`); matches on the agent's
    `VEHICLE_NAME` override, the same identity `simulation_lambda._check_running_tasks`
    and `fwe_host_refresh` use. Raises on an AWS error rather than guessing: a wrong
    "not running" would leave an agent on the old certificate, and retire would then
    cut it off.
    """
    ecs = boto3.client("ecs", region_name=_REGION)
    cluster = f"cms-{stage}-simulation"
    arns: list[str] = []
    token = None
    while True:
        kw = {"cluster": cluster, "family": f"cms-{stage}-fwe-agent", "desiredStatus": "RUNNING"}
        if token:
            kw["nextToken"] = token
        resp = ecs.list_tasks(**kw)
        arns.extend(resp.get("taskArns", []))
        token = resp.get("nextToken")
        if not token:
            break
    for i in range(0, len(arns), 100):
        for t in ecs.describe_tasks(cluster=cluster, tasks=arns[i:i + 100]).get("tasks", []):
            for c in (t.get("overrides") or {}).get("containerOverrides") or []:
                for kv in c.get("environment") or []:
                    if kv.get("name") == "VEHICLE_NAME" and (kv.get("value") or "").startswith(vin):
                        return True
    return False


# ── Phase: plan ───────────────────────────────────────────────────────────────

def _phase_plan(ddb, iot, table: str, stage: str, region: str, account: str) -> list[dict]:
    """Build the rotation scope; return the list of in-scope row dicts."""
    rows = _scan_all(ddb, table)

    # Collect policy-level ACTIVE cert ARNs (superseded or outside-table).
    policy_targets: set[str] = set()
    for pol in _CMS_VEHICLE_POLICIES:
        policy_targets.update(_collect_policy_targets(iot, pol))

    scope = []
    refused = 0
    superseded_total = 0
    states = {_ST_FRESH: 0, _ST_ADOPT: 0, _ST_COMMITTED: 0, _ST_DONE: 0}

    # Track live cert ARNs and thing-superseded cert ARNs so we can classify
    # the policy_targets set below.
    row_cert_arns: set[str] = set()
    thing_superseded_arns: set[str] = set()

    for row in rows:
        vid = row.get("vehicleId", "")
        # A refused row's certificate is still a row certificate: record it before the
        # refusal check, or the policy-target report calls every not-yet-migrated row's
        # certificate "outside the table".
        for attr in ("certificateArn", _ROT_OLD_ATTR, _REVIN_OLD_ATTR):
            if row.get(attr):
                row_cert_arns.add(row[attr])
        reason = _row_refused(row)
        if reason:
            print(f"  plan: SKIP {vid}: {reason}")
            refused += 1
            continue

        thing = row.get("thingName", row.get("vin", ""))
        row_cert_arn = row.get("certificateArn", "")
        all_principals = _list_thing_principals(iot, thing)

        state, reason = _rotation_state(iot, row, all_principals)
        if reason:
            print(f"  plan: SKIP {vid}: {reason}")
            refused += 1
            continue
        states[state] += 1

        # The certificate this rotation is retiring: the recorded one, or, for a row
        # to adopt, the legacy oldCertificateArn. It is handled by retire's explicit
        # path, so it is not "superseded" (W2: listing it twice made delete exit 2).
        rotating_out = (
            row.get(_REVIN_OLD_ATTR, "") if state == _ST_ADOPT else row.get(_ROT_OLD_ATTR, "")
        )

        # Find any superseded ACTIVE certs on the same thing (union: all other
        # principals, regardless of whether they are also policy targets).
        superseded = [
            p for p in all_principals
            if p != row_cert_arn and p != rotating_out
        ]
        thing_superseded_arns.update(superseded)
        superseded_total += len(superseded)

        old_note = (
            f", rotating out {_get_cert_id_from_arn(rotating_out)[:8]}"
            if rotating_out and rotating_out != row_cert_arn else ""
        )
        print(
            f"  plan: {vid}: {state}, live {_get_cert_id_from_arn(row_cert_arn)[:8]}"
            f"{old_note}, {len(superseded)} superseded"
        )

        scope_entry = dict(row)
        scope_entry["_superseded"] = superseded
        scope_entry["_rotation_state"] = state
        scope.append(scope_entry)

    # § D6 third leg: classify every ACTIVE cert targeted by the CMS vehicle policies.
    #   row-cert           — current live certificateArn for an in-scope row
    #   superseded-on-thing — attached to a row's thing but not its live cert
    #   outside-table      — targeted by policy but not referenced by any row or thing;
    #                        these are reported here but NEVER rotated or retired.
    outside_table: list[str] = []
    for cert_arn in sorted(policy_targets):
        cert_id = _get_cert_id_from_arn(cert_arn)
        if cert_arn in row_cert_arns:
            label = "row-cert"
        elif cert_arn in thing_superseded_arns:
            label = "superseded-on-thing"
        else:
            label = "outside-table"
            outside_table.append(cert_id)
        print(f"  plan: policy-target {cert_id[:8]} [{label}]")

    if outside_table:
        digests = " ".join(cid[:8] for cid in outside_table)
        print(
            f"plan: {len(outside_table)} outside-table cert(s) targeted by CMS "
            f"vehicle policies (not rotated or retired): {digests}"
        )

    in_flight = states[_ST_ADOPT] + states[_ST_COMMITTED]
    print(
        f"plan: {len(scope)} in-scope ({states[_ST_FRESH]} fresh, {in_flight} in flight "
        f"[{states[_ST_ADOPT]} to adopt from oldCertificateArn], {states[_ST_DONE]} done), "
        f"{refused} refused, "
        f"{superseded_total} superseded certs, "
        f"{len(outside_table)} outside-table, stage={stage}"
    )
    return scope


# ── Phase: rotate ─────────────────────────────────────────────────────────────

def _model_thing_type(ddb, stage: str, vid: str) -> str:
    """The vehicle's model thing type (SDV OTA D4): its registry row's ``modelManifestName``.

    Raises ``ValueError`` when the row or the name is missing or not a valid type name.
    """
    item = ddb.get_item(
        TableName=f"cms-{stage}-storage-vehicles",
        Key={"vehicleId": {"S": vid}},
        ConsistentRead=True,
        ProjectionExpression="modelManifestName",
    ).get("Item") or {}
    return validate_thing_type_name((item.get("modelManifestName") or {}).get("S"))


def _phase_rotate(ddb, sm, iot, table: str, stage: str, region: str, account: str,
                  scope: list[dict], apply: bool) -> int:
    """Mint new certs, write secrets, provision, update rows, verify, restart agents."""
    errors = 0
    for row in scope:
        vid = row.get("vehicleId", "")
        vin = row.get("vin", "")
        thing = row.get("thingName", vin)
        cert_arn = row.get("certificateArn", "")
        cert_id = row.get("certificateId", "")
        secret_arn = row.get("certSecretArn", "")

        # _phase_plan classified the row (module docstring, "Row attributes"):
        #   done          verified in a prior run; skip.
        #   in-flight     new cert committed, verify/restart not confirmed; resume at 5.
        #   in-flight-legacy  the same, recorded by an earlier version of this script in
        #                 revin's oldCertificateArn; move it to rotationOldCertificateArn
        #                 first, then resume at 5.
        #   fresh         steps 1-6.
        state = row["_rotation_state"]

        if state == _ST_DONE:
            print(f"  rotate: SKIP {vid}: already rotated")
            continue

        if not apply:
            if state == _ST_ADOPT:
                print(
                    f"  rotate: PLAN {vid}: would move oldCertificateArn to "
                    f"{_ROT_OLD_ATTR}, then resume verify+restart"
                )
            elif state == _ST_COMMITTED:
                print(
                    f"  rotate: PLAN {vid}: would resume verify+restart "
                    f"(cert committed, marker absent)"
                )
            else:
                print(f"  rotate: PLAN {vid}: would rotate cert {cert_id[:8]}")
            continue

        try:
            if state == _ST_ADOPT:
                # Take over an in-flight rotation recorded in revin's attribute. The
                # condition pins the exact state plan saw, so a concurrent writer wins.
                legacy_old = row.get(_REVIN_OLD_ATTR, "")
                ddb.update_item(
                    TableName=table,
                    Key={"vehicleId": {"S": vid}},
                    UpdateExpression=f"SET {_ROT_OLD_ATTR} = :old REMOVE {_REVIN_OLD_ATTR}",
                    ExpressionAttributeValues={
                        ":old": {"S": legacy_old},
                        ":live": {"S": cert_arn},
                    },
                    ConditionExpression=(
                        f"{_REVIN_OLD_ATTR} = :old AND certificateArn = :live "
                        f"AND attribute_not_exists({_ROT_OLD_ATTR})"
                    ),
                )
                new_cert_arn = cert_arn
                new_cert_id = cert_id
            elif state == _ST_COMMITTED:
                # Resume at step 5: the new cert was already committed to DDB in a
                # previous (interrupted) run.  Skip steps 1-4; go straight to verify.
                new_cert_arn = cert_arn
                new_cert_id = cert_id
            else:
                # SDV OTA D4: refuse a vehicle without a usable model thing type before
                # any write (the re-provision below types its thing).
                thing_type_name = _model_thing_type(ddb, stage, vid)

                # Step 1: record the cert being rotated out before minting (conditional
                # on cert id). Never revin's oldCertificateArn (module docstring).
                ddb.update_item(
                    TableName=table,
                    Key={"vehicleId": {"S": vid}},
                    UpdateExpression=f"SET {_ROT_OLD_ATTR} = :old",
                    ExpressionAttributeValues={
                        ":old": {"S": cert_arn},
                        ":expected": {"S": cert_id},
                    },
                    ConditionExpression=(
                        f"certificateId = :expected AND (attribute_not_exists({_ROT_OLD_ATTR}) "
                        f"OR {_ROT_OLD_ATTR} = :old)"
                    ),
                )

                # Step 2: mint new certificate
                new_cert = iot.create_keys_and_certificate(setAsActive=True)
                new_cert_arn = new_cert["certificateArn"]
                new_cert_id = new_cert["certificateId"]
                new_cert_pem = new_cert["certificatePem"]
                new_private_key = new_cert["keyPair"]["PrivateKey"]

                # Write new secret version through the canonical writer (D4).
                _vc_store_material(
                    sm,
                    stage=stage,
                    vehicle_id=vid,
                    certificate_id=new_cert_id,
                    certificate_pem=new_cert_pem,
                    private_key=new_private_key,
                )

                # Step 3: post_mint_provision — attaches to the same thing with EXCLUSIVE_THING
                # and the scoped policy.  Both old and new certs on the thing is valid (item 7).
                # The new key was stored (step 2) for the car's simulators.
                post_mint_provision(iot, stage, thing, vid, new_cert_arn,
                                    thing_type_name=thing_type_name, sim_clients=True)

                # Step 4: commit row (certificateId, certificateArn, certSecretCertificateId)
                # Conditional on the recorded old cert and cert id, so a concurrent run
                # (or a re-VIN) can't clobber.
                ddb.update_item(
                    TableName=table,
                    Key={"vehicleId": {"S": vid}},
                    UpdateExpression=(
                        "SET certificateId = :ncid, certificateArn = :nca, "
                        "certSecretCertificateId = :ncid"
                    ),
                    ExpressionAttributeValues={
                        ":ncid": {"S": new_cert_id},
                        ":nca": {"S": new_cert_arn},
                        ":expected_old": {"S": cert_arn},
                        ":expected_cid": {"S": cert_id},
                    },
                    ConditionExpression=(
                        f"{_ROT_OLD_ATTR} = :expected_old AND certificateId = :expected_cid"
                    ),
                )

            # Step 5a: the new certificate must hold exactly the two CMS device policies
            # (T4.5 Accept; the sim policy since issue 2026-12-17-device-policy-sim-client-ids-any-cert). Nothing is skipped in TestAuthorization below, so it evaluates the
            # policy set the device actually gets. (A skip list naming a policy that is not
            # attached is rejected by IoT: the T4.5 failure of 2026-10-04.)
            attached = _attached_policy_names(iot, new_cert_arn)
            if sorted(attached) != _DEVICE_POLICIES:
                print(
                    f"  rotate: ERROR {vid}: new cert {new_cert_id[:8]} has "
                    f"{len(attached)} attached policies, not exactly {' + '.join(_DEVICE_POLICIES)}",
                    file=sys.stderr,
                )
                errors += 1
                continue

            # Step 5b: verify (TestAuthorization) — failure is an error, not a warning.
            other = next(
                (r for r in scope if r.get("vehicleId") != vid), row
            )
            veh_a = Vehicle(thing_name=thing, vehicle_id=vid)
            veh_b = Vehicle(
                thing_name=other.get("thingName", other.get("vin", thing)),
                vehicle_id=other.get("vehicleId", vid),
            )
            vresult = verify_vehicle(iot, stage, region, account, veh_a, veh_b,
                                     new_cert_arn, [], sim_clients=True)  # step 5a checked
            if not vresult.get("passed"):
                print(f"  rotate: ERROR {vid}: TestAuthorization failed",
                      file=sys.stderr)
                errors += 1
                continue  # do not print OK; operator must investigate

            # Step 6: restart the vehicle's agent, ONLY if one is running. _agent_start
            # starts an agent unconditionally, and starting one for every rotated vehicle
            # would put ~22 agents on a host sized for about 3 (simulation_stack.py
            # sizing note). A vehicle with no running agent picks up the new
            # certificate the next time an agent starts (cert-init reads the secret).
            if _agent_running(vin, stage):
                restart_resp = _restart_agent(vin, vid, stage)  # W3: pass stage through
                sc = restart_resp.get("statusCode", 0) if isinstance(restart_resp, dict) else 0
                if sc not in (200, 201, 202):
                    # Name the refusal (e.g. every CAN bus taken, issue
                    # 2026-11-11-fwe-agent-cap-not-enforced), not only its status.
                    print(f"  rotate: ERROR {vid}: agent restart returned status {sc}"
                          f"{_restart_error_text(restart_resp)}",
                          file=sys.stderr)
                    errors += 1
                    continue  # do not print OK; operator must investigate
            else:
                print(f"  rotate: {vid}: no running agent; not started")

            # W3: record that both verify and restart succeeded.  retire refuses rows
            # without this field (safety gate: avoids retiring the cert that a
            # still-running agent is using).
            ddb.update_item(
                TableName=table,
                Key={"vehicleId": {"S": vid}},
                UpdateExpression=f"SET {_ROT_MARKER_ATTR} = :ts",
                ExpressionAttributeValues={
                    ":ts": {"S": datetime.datetime.now(datetime.timezone.utc).isoformat()},
                },
            )

            print(f"  rotate: OK {vid}: new cert {new_cert_id[:8]}")

        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code == "ConditionalCheckFailedException":
                print(f"  rotate: SKIP {vid}: concurrent modification detected")
            else:
                print(f"  rotate: ERROR {vid}: {exc}", file=sys.stderr)
                errors += 1
        except Exception as exc:
            print(f"  rotate: ERROR {vid}: {exc}", file=sys.stderr)
            errors += 1

    return 1 if errors else 0


# ── Phase: retire ─────────────────────────────────────────────────────────────

def _phase_retire(ddb, iot, table: str, scope: list[dict], apply: bool) -> int:
    """Detach and set INACTIVE old and superseded certificates.

    Never touches the certificate currently named in the row as live.
    Checks share before acting on superseded certs (M2 mutation guard).
    """
    errors = 0
    for row in scope:
        vid = row.get("vehicleId", "")
        thing = row.get("thingName", row.get("vin", ""))
        live_cert_arn = row.get("certificateArn", "")
        live_cert_id = _get_cert_id_from_arn(live_cert_arn)
        old_cert_arn = row.get(_ROT_OLD_ATTR, "")

        if not old_cert_arn:
            print(f"  retire: SKIP {vid}: no {_ROT_OLD_ATTR} (not yet rotated)")
            continue

        # W3 gate: refuse rows where rotation was never confirmed.  If rotate
        # minted a new cert but its verify or restart step failed, the recorded old cert
        # is the one the running agent is still using.  Retiring it would
        # disconnect the vehicle.  rotationVerifiedAt is written only after a passed
        # verify AND a 2xx restart.
        if not row.get(_ROT_MARKER_ATTR):
            print(
                f"  retire: REFUSED {vid}: missing rotationVerifiedAt — "
                f"rotation verify+restart has not been confirmed; "
                f"re-run rotate or investigate before retiring",
                file=sys.stderr,
            )
            errors += 1
            continue

        old_cert_id = _get_cert_id_from_arn(old_cert_arn)

        # M1 guard: never retire the live certificate.
        if old_cert_arn == live_cert_arn or old_cert_id == live_cert_id:
            print(f"  retire: SKIP {vid}: {_ROT_OLD_ATTR} matches live cert — refusing",
                  file=sys.stderr)
            errors += 1
            continue

        if not apply:
            print(f"  retire: PLAN {vid}: would retire old cert {old_cert_id[:8]}")
        else:
            try:
                _detach_cert_from_thing(iot, thing, old_cert_arn)
                _detach_cert_from_all_policies(iot, old_cert_arn)
                iot.update_certificate(certificateId=old_cert_id, newStatus="INACTIVE")
                print(f"  retire: OK {vid}: retired old cert {old_cert_id[:8]}")
            except Exception as exc:
                print(f"  retire: ERROR {vid}: {exc}", file=sys.stderr)
                errors += 1

        # Retire superseded certs (from plan scope), with share check (M2 guard).
        retired_sup_arns: list[str] = []
        for sup_arn in row.get("_superseded", []):
            sup_id = _get_cert_id_from_arn(sup_arn)
            if sup_arn == live_cert_arn:
                continue  # never the live cert
            # Share check: skip if this cert is attached to more than one thing.
            things_with_sup = _list_principal_things(iot, sup_arn)
            if len(things_with_sup) > 1:
                print(f"  retire: SKIP superseded {sup_id[:8]}: shared with {len(things_with_sup)} things")
                continue
            if not apply:
                print(f"  retire: PLAN superseded {sup_id[:8]}: would retire")
            else:
                try:
                    _detach_cert_from_thing(iot, thing, sup_arn)
                    _detach_cert_from_all_policies(iot, sup_arn)
                    iot.update_certificate(certificateId=sup_id, newStatus="INACTIVE")
                    retired_sup_arns.append(sup_arn)
                    print(f"  retire: OK superseded {sup_id[:8]}")
                except Exception as exc:
                    print(f"  retire: ERROR superseded {sup_id[:8]}: {exc}", file=sys.stderr)
                    errors += 1

        # Record retired superseded ARNs on the row so delete can find them
        # even after retire has detached them from the thing (§ D6).
        if retired_sup_arns and apply:
            try:
                ddb.update_item(
                    TableName=table,
                    Key={"vehicleId": {"S": vid}},
                    UpdateExpression="SET retiredSupersededArns = :arns",
                    ExpressionAttributeValues={
                        ":arns": {"S": json.dumps(retired_sup_arns)}
                    },
                )
            except Exception as exc:
                print(f"  retire: ERROR {vid}: could not record retiredSupersededArns: {exc}",
                      file=sys.stderr)
                errors += 1

    return 1 if errors else 0


# ── Phase: delete ─────────────────────────────────────────────────────────────

def _phase_delete(ddb, iot, table: str, scope: list[dict], apply: bool) -> int:
    """Delete INACTIVE retired certificates.  Refuses any cert that is not INACTIVE.

    When every one of a row's targets is deleted or already gone (apply only), removes
    the row's rotationOldCertificateArn, rotationVerifiedAt and retiredSupersededArns,
    conditional on the row still naming the same old cert, live cert and recorded
    superseded list, so the next rotation sees the row as fresh.

    For each rotated row: the recorded old cert, then the superseded certs retire recorded.
    A cert that no longer exists (ResourceNotFoundException only) was deleted by an earlier
    run; it is skipped, not refused, and does not stop the row's other certs, so a re-run
    after a partial failure finishes the job. Never deletes the row's live cert.
    """
    errors = 0
    refused = 0
    deleted = 0
    gone = 0
    cleared = 0
    for row in scope:
        vid = row.get("vehicleId", "")
        old_cert_arn = row.get(_ROT_OLD_ATTR, "")
        live_cert_arn = row.get("certificateArn", "")
        if not old_cert_arn or old_cert_arn == live_cert_arn:
            continue
        targets = [("old cert", old_cert_arn)] + [
            ("superseded", a) for a in row.get("_superseded", [])
        ]
        row_ok = True  # every target deleted or already gone
        for label, arn in targets:
            cid = _get_cert_id_from_arn(arn)
            if arn == live_cert_arn or cid == _get_cert_id_from_arn(live_cert_arn):
                print(f"  delete: REFUSED {vid}: {label} {cid[:8]} is the live cert",
                      file=sys.stderr)
                refused += 1
                row_ok = False
                continue
            try:
                status = _cert_status_or_none(iot, cid)
            except ClientError as exc:
                print(f"  delete: ERROR {vid}: {label} {cid[:8]}: status lookup failed: "
                      f"{exc.response['Error']['Code']}", file=sys.stderr)
                errors += 1
                row_ok = False
                continue
            if status is None:
                gone += 1
                print(f"  delete: {vid}: {label} {cid[:8]} already deleted")
                continue
            if status != "INACTIVE":
                print(
                    f"  delete: REFUSED {vid}: {label} {cid[:8]} "
                    f"has status={status!r} (must be INACTIVE)",
                    file=sys.stderr,
                )
                refused += 1
                row_ok = False
                continue
            if not apply:
                print(f"  delete: PLAN {vid}: would delete {label} {cid[:8]}")
                continue
            try:
                iot.delete_certificate(certificateId=cid, forceDelete=False)
                deleted += 1
                print(f"  delete: OK {vid}: deleted {label} {cid[:8]}")
            except Exception as exc:
                print(f"  delete: ERROR {vid}: {label} {cid[:8]}: {exc}", file=sys.stderr)
                errors += 1
                row_ok = False

        # Every certificate this rotation retired is gone: clear the row's rotation
        # state, so a later rotation sees the row as fresh instead of "already
        # rotated" (issue 2026-10-05-iot-key-delivery-follow-ons). Conditional on
        # the row still naming the same old and live certificates, so a rotation
        # or re-mint that ran in between is not wiped.
        if not row_ok:
            continue
        if not apply:
            print(f"  delete: PLAN {vid}: would clear {_ROT_OLD_ATTR}, {_ROT_MARKER_ATTR}, "
                  f"retiredSupersededArns")
            continue
        # The superseded list must also be the one read: a retire re-run between this
        # run's scan and the update could have recorded more certs, which delete never
        # saw and which the REMOVE would otherwise orphan (review cycle 1 suggestion).
        recorded_sup = row.get("retiredSupersededArns")
        if recorded_sup is None:
            sup_cond = "attribute_not_exists(retiredSupersededArns)"
            sup_values: dict = {}
        else:
            sup_cond = "retiredSupersededArns = :sup"
            sup_values = {":sup": {"S": recorded_sup}}
        try:
            ddb.update_item(
                TableName=table,
                Key={"vehicleId": {"S": vid}},
                UpdateExpression=f"REMOVE {_ROT_OLD_ATTR}, {_ROT_MARKER_ATTR}, retiredSupersededArns",
                ConditionExpression=(
                    f"{_ROT_OLD_ATTR} = :old AND certificateArn = :live AND {sup_cond}"
                ),
                ExpressionAttributeValues={
                    ":old": {"S": old_cert_arn},
                    ":live": {"S": live_cert_arn},
                    **sup_values,
                },
            )
            cleared += 1
            print(f"  delete: OK {vid}: cleared rotation markers")
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
            print(f"  delete: ERROR {vid}: could not clear rotation markers: {code}",
                  file=sys.stderr)
            errors += 1

    print(f"delete: {deleted} deleted, {gone} already deleted, {cleared} rows cleared, "
          f"{refused} refused, {errors} errors")
    if refused > 0:
        return 2  # precondition failures
    return 1 if errors else 0


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Rotate vehicle IoT certificates and Secrets Manager secrets.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--stage", default="staging")
    parser.add_argument(
        "--phase", required=True, choices=("plan", "rotate", "retire", "delete"),
    )
    parser.add_argument("--apply", action="store_true", default=False)
    parser.add_argument("--account-id", dest="account_id", default=None)
    parser.add_argument("--region", default=_REGION)
    args = parser.parse_args()

    if args.apply and not args.account_id:
        print("REFUSED: --apply needs --account-id", file=sys.stderr)
        return 2

    session = boto3.Session(region_name=args.region)
    sts = session.client("sts")
    account = sts.get_caller_identity()["Account"]
    if args.account_id and account != args.account_id:
        print(
            f"REFUSED: credentials are for {account}, "
            f"but --account-id is {args.account_id}",
            file=sys.stderr,
        )
        return 2

    ddb = session.client("dynamodb")
    sm = session.client("secretsmanager")
    iot = session.client("iot")
    table = f"cms-{args.stage}-storage-vehicle-certificates"
    region = args.region
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"{mode} stage={args.stage} phase={args.phase} region={region}")

    scope = _phase_plan(ddb, iot, table, args.stage, region, account)

    if args.phase == "plan":
        return 0

    if args.phase == "rotate":
        return _phase_rotate(
            ddb, sm, iot, table, args.stage, region, account, scope, args.apply
        )

    if args.phase == "retire":
        # Re-read scope with rotationOldCertificateArn populated after rotate has run
        rows = _scan_all(ddb, table)
        scope_for_retire = []
        for row in rows:
            if _row_refused(row):
                continue
            thing = row.get("thingName", row.get("vin", ""))
            row_cert_arn = row.get("certificateArn", "")
            # Union: all other certs on the thing, regardless of policy targets (§ D6).
            all_principals = _list_thing_principals(iot, thing)
            # W2: exclude the recorded old cert (and live cert) when building _superseded.
            old_arn = row.get(_ROT_OLD_ATTR, "")
            superseded = [p for p in all_principals if p != row_cert_arn and p != old_arn]
            scope_entry = dict(row)
            scope_entry["_superseded"] = superseded
            scope_for_retire.append(scope_entry)
        return _phase_retire(ddb, iot, table, scope_for_retire, args.apply)

    if args.phase == "delete":
        rows = _scan_all(ddb, table)
        scope_for_delete = []
        for row in rows:
            if _row_refused(row):
                continue
            scope_entry = dict(row)
            # Superseded ARNs were recorded during retire; don't re-scan thing
            # principals because retire has already detached them (§ D6).
            scope_entry["_superseded"] = json.loads(row.get("retiredSupersededArns", "[]"))
            scope_for_delete.append(scope_entry)
        return _phase_delete(ddb, iot, table, scope_for_delete, args.apply)

    print(f"Unknown phase: {args.phase}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main() or 0)
