# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Apply a pre-computed pattern-sample plan and clean it up.

Spec: .kiro/specs/2026-11-10-quality-agent-sovd-reads/spec.md D10.

``apply_plan`` brings each car in the plan online in order:

  1. Mint a certificate (if ``mint_certificate`` is True) via the ``provision`` callable.
  2. Write ``faultState`` to ``cms-{stage}-storage-vehicles``, conditional on
     ``attribute_not_exists(faultState)``.
  3. Start the FWE agent via ``POST /api/simulation/agent/start``.

A manifest is created at ``manifest_path`` (O_EXCL, mode 0600, never under /tmp).
Every write is preceded by an ``intent`` log entry and followed by a ``done`` entry
so ``cleanup`` can undo exactly what succeeded, in reverse, even after a crash.

``cleanup`` reads the manifest and undoes entries in reverse order, processing both
``done`` entries and ``intent`` entries that have no corresponding ``done``:
  stop agent → remove faultState (conditional) → retire certificate (only what this
  manifest minted and whose cert row still matches).  Idempotent on re-run.
  Never retires a car's certificate when that car's agent stop failed.

Plan dict shape::

    {
        "run_id": str,        # per-apply id recorded in the manifest
        "cars": [
            {
                "vin": str,
                "role": str,          # "affected" | "control"
                "mint_certificate": bool,
                "fault_codes": [...],
                "fault_state": dict | None,
                "start_agent": True,
            }
        ]
    }
"""

from __future__ import annotations

import json
import os
import re
import sys

from botocore.exceptions import ClientError

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_HANDLER_DIR = os.path.join(
    _SCRIPTS_DIR, "..", "..", "modules", "cms_ui", "source", "handlers", "main_api"
)
for _p in (_SCRIPTS_DIR, _HANDLER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# W3: VIN format for manifest validation
_VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")

# ── Manifest helpers ──────────────────────────────────────────────────────────


def _refuse_tmp(path: str) -> None:
    """Raise ValueError if path resolves under /tmp or /private/tmp (resolve symlinks).

    """
    real = os.path.realpath(path)
    for blocked in ("/tmp", "/private/tmp"):
        if real == blocked or real.startswith(blocked + os.sep):
            raise ValueError(
                f"Manifest path {path!r} resolves under a temporary directory "
                f"({blocked}). Use a path outside /tmp."
            )


def _read_manifest(path: str) -> dict:
    with open(path) as f:
        return json.load(f)


def _write_manifest(path: str, data: dict) -> None:
    """Atomic write via a sibling .tmp file (mode 0600), then os.replace."""
    tmp = path + ".tmp"
    try:
        # Open with O_CREAT|O_WRONLY and mode 0600 so the replacement keeps the
        # restricted permissions (os.replace moves the inode on POSIX).
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, default=str)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _append_log(path: str, entry: dict) -> None:
    """Append one entry to the manifest log.

    Called BEFORE every real write (mutant-5: if the actual write happens before
    _append_log the intent ordering test fails).
    """
    data = _read_manifest(path)
    data["log"].append(entry)
    _write_manifest(path, data)


# ── Certificate helpers (ported from live_tier_roster._cert_id / _roster_minted) ──


def _cert_id_from_table(cert_tbl, vehicle_id: str):
    """Return the current certificateId ('' if the row has none, None if no row).

    Copied from live_tier_roster._cert_id.
    """
    item = cert_tbl.get_item(
        Key={"vehicleId": vehicle_id},
        ConsistentRead=True,
        ProjectionExpression="vehicleId, certificateId",
    ).get("Item")
    if not isinstance(item, dict):
        return None
    return str(item.get("certificateId") or "")


def _manifest_minted(recorded_cert_id: str, current_cert_id) -> bool:
    """True iff the cert this manifest recorded still matches the vehicle's cert row.

    Analogous to live_tier_roster._roster_minted.

    """
    return (
        isinstance(recorded_cert_id, str)
        and bool(recorded_cert_id)
        and current_cert_id == recorded_cert_id
    )


# ── Default callables ─────────────────────────────────────────────────────────


def _default_invoke_sim(session, stage: str):
    """Return an invoke_sim callable that invokes the simulation Lambda directly.

    W1: a Lambda FunctionError or a payload without statusCode is an error.
    """

    def invoke_sim(path: str, body: dict):
        lam = session.client("lambda")
        event = {
            "httpMethod": "POST",
            "path": path,
            "body": json.dumps(body),
            "queryStringParameters": {},
            "headers": {"Content-Type": "application/json"},
            "requestContext": {
                "authorizer": {
                    "claims": {
                        "cognito:groups": "platform-admin",
                        "sub": "pattern-sample-online",
                    }
                }
            },
        }
        resp = lam.invoke(
            FunctionName=f"cms-{stage}-simulation-api",
            InvocationType="RequestResponse",
            Payload=json.dumps(event).encode(),
        )
        # W1: FunctionError means the Lambda itself crashed (timeout, OOM, unhandled exception).
        if resp.get("FunctionError"):
            raise RuntimeError(
                f"Lambda FunctionError ({resp['FunctionError']}): {path}"
            )
        payload = json.loads(resp["Payload"].read())
        # W1: a payload without statusCode indicates a Lambda crash or malformed response.
        if "statusCode" not in payload:
            raise RuntimeError(
                f"Lambda response missing statusCode — possible crash at {path}: {payload!r}"
            )
        status = int(payload["statusCode"])
        try:
            body_out = json.loads(payload.get("body") or "{}")
        except (json.JSONDecodeError, TypeError):
            body_out = payload
        return status, body_out

    return invoke_sim


def _default_provision(session, stage: str):
    """Return a provision callable backed by vehicle_cert_provision.provision_for_operator."""
    from vehicle_cert_provision import provision_for_operator  # noqa: PLC0415

    def provision(vin: str) -> str:
        result = provision_for_operator(session, stage=stage, vehicle_id=vin)
        return str(result["certificateId"])

    return provision


def _default_retire(session, stage: str):
    """Return a retire callable backed by vehicle_iot_teardown.remove_vehicle_credentials."""
    import vehicle_iot_teardown as _iot_td  # noqa: PLC0415

    def retire(vehicle_id: str, vin: str) -> None:
        ddb = session.resource("dynamodb")
        iot = session.client("iot")
        sm = session.client("secretsmanager")
        cert_tbl = ddb.Table(f"cms-{stage}-storage-vehicle-certificates")
        _iot_td.remove_vehicle_credentials(
            iot,
            sm,
            cert_tbl,
            stage=stage,
            vehicle_id=vehicle_id,
            vin=vin,
        )

    return retire


# ── Public API ────────────────────────────────────────────────────────────────


def apply_plan(
    plan: dict,
    *,
    session,
    stage: str,
    manifest_path: str,
    run_id: str = "",
    invoke_sim=None,
    provision=None,
    log=print,
) -> dict:
    """Apply a pattern-sample plan.

    Returns ``{"status": "done", "manifest": manifest_path}`` on success.
    On failure runs cleanup (from finally) then re-raises.
    ``run_id`` is recorded in the manifest for idempotent cleanup.
    """
    _refuse_tmp(manifest_path)

    if invoke_sim is None:
        invoke_sim = _default_invoke_sim(session, stage)
    if provision is None:
        provision = _default_provision(session, stage)

    # Create manifest with O_EXCL mode 0600 — raises FileExistsError if already present.
    fd = os.open(manifest_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"stage": stage, "run_id": run_id, "log": []}, f, indent=2)

    _exc: BaseException | None = None

    try:
        for car in plan.get("cars", []):
            vin: str = car["vin"]
            role: str = car.get("role", "")
            mint_cert: bool = bool(car.get("mint_certificate", False))
            fault_state = car.get("fault_state")
            start_agent: bool = bool(car.get("start_agent", False))

            # ── 1. Mint certificate ───────────────────────────────────────────
            if mint_cert:
                # happens first so the intent-ordering test detects it.
                _append_log(manifest_path, {
                    "vin": vin, "role": role, "op": "mint", "step": "intent",
                })

                cert_id = provision(vin)

                _append_log(manifest_path, {
                    "vin": vin, "role": role, "op": "mint", "step": "done",
                    "certificateId": cert_id,
                })
                log(f"{vin}: minted certificate {cert_id[:8]}...")

            # ── 2. Write faultState ───────────────────────────────────────────
            if fault_state is not None:
                request_id: str = str(fault_state.get("requestId") or "")

                _append_log(manifest_path, {
                    "vin": vin, "role": role, "op": "fault_state", "step": "intent",
                    "requestId": request_id,
                })

                ddb = session.resource("dynamodb")
                tbl = ddb.Table(f"cms-{stage}-storage-vehicles")
                # attribute_not_exists guards against silently overwriting a concurrent write.
                tbl.update_item(
                    Key={"vehicleId": vin},
                    UpdateExpression="SET faultState = :fs",
                    ConditionExpression="attribute_not_exists(faultState)",
                    ExpressionAttributeValues={":fs": fault_state},
                )

                _append_log(manifest_path, {
                    "vin": vin, "role": role, "op": "fault_state", "step": "done",
                    "requestId": request_id,
                })
                log(f"{vin}: wrote faultState (requestId={request_id})")

            # ── 3. Start agent ────────────────────────────────────────────────
            if start_agent:
                _append_log(manifest_path, {
                    "vin": vin, "role": role, "op": "start", "step": "intent",
                })

                status, resp = invoke_sim(
                    "/api/simulation/agent/start", {"vin": vin, "vehicleId": vin}
                )
                if status < 200 or status >= 300:
                    raise RuntimeError(
                        f"{vin}: agent/start returned HTTP {status}: {resp}"
                    )

                _append_log(manifest_path, {
                    "vin": vin, "role": role, "op": "start", "step": "done",
                    "response": resp,
                })
                log(f"{vin}: started agent")

    except BaseException as exc:  # noqa: BLE001 — catch Ctrl-C (KeyboardInterrupt) too
        _exc = exc
    finally:
        if _exc is not None:
            cleanup_result = cleanup(
                manifest_path,
                session=session,
                stage=stage,
                invoke_sim=invoke_sim,
                retire=None,
                log=log,
            )
            log(f"cleanup after failure: {json.dumps(cleanup_result)}")

    if _exc is not None:
        raise _exc

    return {"status": "done", "manifest": manifest_path}


def cleanup(
    manifest_path: str,
    *,
    session,
    stage: str,
    invoke_sim=None,
    retire=None,
    log=print,
) -> dict:
    """Undo entries from the manifest in reverse order.

    Processes both ``done`` entries and ``intent`` entries that have no
    corresponding ``done`` (write may have landed before the crash):

    * ``start``: ``POST /api/simulation/agent/stop {"vehicleId": vin}``.
      W1: 2xx is OK only when body's ``scope`` is ``"vehicle"``; 404 means unknown
      vehicle and is an error.  scope=cluster is never acceptable.
    * ``fault_state``: ``REMOVE faultState`` conditional on
      ``faultState.setBy = "pattern-sample-online"`` **and** the recorded
      ``requestId``.  ConditionalCheckFailedException → already removed → skipped.
    * ``mint``: retire the certificate only when the manifest's recorded
      ``certificateId`` still equals the cert row's current id.
      C1: never retire a car's cert when that car's agent stop failed.
      A mint ``intent`` with no ``done`` is reported — no cert id to retire.

    W3: validates every entry (op, step, VIN) before any call; refuses the whole
    manifest if one is malformed.  Uses the manifest's recorded ``stage``; refuses
    if the passed ``stage`` differs.

    Idempotent on re-run.  Writes nothing else.
    """
    if retire is None:
        retire = _default_retire(session, stage)
    if invoke_sim is None:
        invoke_sim = _default_invoke_sim(session, stage)  # C1: fill default like retire

    try:
        manifest = _read_manifest(manifest_path)
    except FileNotFoundError:
        log("cleanup: manifest not found — nothing to undo")
        return {"status": "nothing"}

    # W3: use manifest's recorded stage; refuse if the caller's stage differs.
    manifest_stage = str(manifest.get("stage") or "")
    if manifest_stage and manifest_stage != stage:
        raise ValueError(
            f"cleanup: manifest stage {manifest_stage!r} != passed stage {stage!r}; "
            "pass --stage matching the manifest or omit --stage to use the manifest's."
        )

    log_entries: list[dict] = manifest.get("log", [])

    # W3: validate ALL entries before any call.
    for entry in log_entries:
        op = entry.get("op", "")
        step = entry.get("step", "")
        vin = entry.get("vin", "")
        if op not in ("mint", "fault_state", "start"):
            raise ValueError(
                f"cleanup: invalid op {op!r} in manifest; "
                "expected 'mint', 'fault_state', or 'start'"
            )
        if step not in ("intent", "done"):
            raise ValueError(
                f"cleanup: invalid step {step!r} in manifest; expected 'intent' or 'done'"
            )
        if not _VIN_RE.fullmatch(vin):
            raise ValueError(
                f"cleanup: VIN {vin!r} in manifest does not match "
                r"^[A-HJ-NPR-Z0-9]{17}$"
            )

    # Build the set of (vin, op) pairs that have a done entry.
    done_vins_ops: set[tuple[str, str]] = {
        (e["vin"], e["op"]) for e in log_entries if e.get("step") == "done"
    }

    # Build the undo list: done entries, plus intent entries with no corresponding done.
    undo_entries: list[dict] = []
    for entry in log_entries:
        step = entry.get("step")
        op = entry.get("op")
        vin = entry.get("vin")
        if step == "done":
            undo_entries.append(entry)
        elif step == "intent" and (vin, op) not in done_vins_ops:
            # Include intent entries where the write may have landed but done was not logged.
            undo_entries.append(entry)

    removed = 0
    errors: list[str] = []
    stop_failed_vins: set[str] = set()  # C1: track which VINs had stop failures

    for entry in reversed(undo_entries):
        vin = entry["vin"]
        op = entry["op"]
        step = entry.get("step", "done")

        try:
            if op == "start":
                # Both done and intent (possible running agent): attempt vehicle-scoped stop.
                status, resp = invoke_sim(
                    "/api/simulation/agent/stop", {"vehicleId": vin}
                )
                scope = (resp or {}).get("scope", "")
                if scope == "cluster":
                    raise RuntimeError(
                        f"{vin}: agent/stop returned scope=cluster — cluster-wide stop "
                        "is never acceptable; ensure vehicleId is in the request body"
                    )
                # W1: 2xx is OK only when scope is "vehicle".
                # W1: 404 means the vehicle is unknown — an error (not "already stopped").
                #     _agent_stop answers 200/scope=vehicle with stopped:0 when no agent runs.
                if 200 <= int(status) < 300:
                    if scope != "vehicle":
                        raise RuntimeError(
                            f"{vin}: agent/stop returned {status} with scope={scope!r}; "
                            "expected scope='vehicle'"
                        )
                else:
                    raise RuntimeError(f"{vin}: agent/stop answered {status}")
                log(f"{vin}: stopped agent (status={status})")
                removed += 1

            elif op == "fault_state":
                # done or intent (write may have landed): attempt conditional REMOVE.
                request_id: str = str(entry.get("requestId") or "")
                ddb = session.resource("dynamodb")
                tbl = ddb.Table(f"cms-{stage}-storage-vehicles")
                try:
                    # Conditional on setBy and requestId so we don't remove another script's data.
                    tbl.update_item(
                        Key={"vehicleId": vin},
                        UpdateExpression="REMOVE faultState",
                        ConditionExpression=(
                            "faultState.setBy = :setby"
                            " AND faultState.requestId = :rid"
                        ),
                        ExpressionAttributeValues={
                            ":setby": "pattern-sample-online",
                            ":rid": request_id,
                        },
                    )
                    log(f"{vin}: removed faultState (requestId={request_id})")
                    removed += 1
                except ClientError as exc:
                    code = exc.response["Error"]["Code"]
                    if code != "ConditionalCheckFailedException":
                        raise
                    log(
                        f"{vin}: faultState already removed or belongs to another "
                        "script — skipping"
                    )

            elif op == "mint":
                if step == "intent":
                    # W2: mint intent with no done — cert id is unknown; report it.
                    log(
                        f"{vin}: WARNING — mint intent with no done entry; "
                        "certificate may be in unknown state — verify manually"
                    )
                else:
                    # C1: skip cert retire when this VIN's agent stop failed.
                    if vin in stop_failed_vins:
                        msg = (
                            f"{vin}: skipping cert retire — agent stop failed for this VIN"
                        )
                        log(msg)
                        errors.append(msg)
                        continue
                    recorded_cert_id: str = str(entry.get("certificateId") or "")
                    ddb = session.resource("dynamodb")
                    cert_tbl = ddb.Table(f"cms-{stage}-storage-vehicle-certificates")
                    current_cert_id = _cert_id_from_table(cert_tbl, vin)
                    if _manifest_minted(recorded_cert_id, current_cert_id):
                        retire(vin, vin)
                        log(f"{vin}: retired certificate {recorded_cert_id[:8]}...")
                        removed += 1
                    else:
                        log(
                            f"{vin}: cert changed or already retired "
                            f"(recorded={recorded_cert_id[:8] if recorded_cert_id else 'none'}"
                            f", current={str(current_cert_id or '')[:8] or 'none'}) — skipping"
                        )

        except Exception as exc:  # noqa: BLE001
            msg = f"{vin}/{op}: cleanup error — {type(exc).__name__}: {exc}"
            log(msg)
            errors.append(msg)
            if op == "start":
                stop_failed_vins.add(vin)  # C1: track so cert retire is skipped

    return {
        "status": "done" if not errors else "partial",
        "removed": removed,
        "errors": errors,
    }
