# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Provision an IoT certificate for a vehicle that already exists.

Spec: ``.kiro/specs/2026-10-09-provision-vehicle-certificate/spec.md`` (D1-D5, D7).

Two callers share ``provision_vehicle_certificate``:

* ``POST /api/v1/vehicles/{vehicleId}/certificate`` in ``index.py`` passes the creation
  path's own writer, ``_issue_vehicle_certificate``.
* Operator scripts (``deployment/scripts/provision_vehicle_certificate.py``, and CMS->ADP
  stage 2's ``live_tier_roster.py``) call ``provision_for_operator``, which passes
  ``make_shared_helper_writer``: the same sequence built from the helpers the creation
  path is pinned to (``check_vehicleid_unique``, ``store_material``,
  ``post_mint_provision``, ``row_fields``).

Who may call is the route's job; this module assumes the caller is allowed and only
refuses on the vehicle's state.

Retry safety (spec D4). A claim on the vehicle row (``certProvisioning``) serialises
attempts. Each certificate an attempt mints is recorded in the claim before its key is
stored. A failed attempt retires what it minted; a claim older than
``CLAIM_LEASE_SECONDS`` (Lambda's maximum run time) is taken over, and the dead
attempt's recorded certificates are retired first. A certificate on the vehicle's thing
that no claim recorded is not this flow's, and the attempt refuses rather than add a
second one beside it. So a retry never leaves two certificates that can authenticate as
the vehicle.

Key material: the private key and certificate PEM exist only inside a writer, which
hands them to ``vehicle_cert_store.store_material`` and nothing else. Nothing here
returns or logs them.
"""

from __future__ import annotations

import re
import time
import uuid
from datetime import datetime, timezone
from typing import Callable, Optional

from botocore.exceptions import ClientError

from iot_device_policy import (
    SCOPED_POLICY_NAME,
    check_vehicleid_unique,
    list_things_with_vehicle_id,
    post_mint_provision,
    validate_thing_type_name,
)
from vehicle_cert_store import PLAINTEXT_ROW_FIELDS, row_fields, secret_name, store_material
from vehicle_iot_teardown import (
    _attached_policies,
    _cert_id,
    _describe_thing,
    _error_code,
    _ignore_not_found,
    _is_cert_arn,
    _principal_things,
    _retrying,
    _thing_principals,
)

CLAIM_ATTRIBUTE = "certProvisioning"
# Lambda's hard maximum run time, so no main_api invocation can hold a claim longer. An
# operator process has no such bound, so every attempt also stops itself before its next
# write once it has run ``CLAIM_LEASE_SECONDS - LEASE_MARGIN_SECONDS`` (``_Deadline``): a
# claim this old belongs to an attempt that is gone or has stopped writing.
CLAIM_LEASE_SECONDS = 900
LEASE_MARGIN_SECONDS = 120

# Onboard data sources, the ones ``index._classify_vehicle`` calls 'onboard'. The create
# path issues a certificate only for these.
ONBOARD_DATA_SOURCES = frozenset({"vehicle-telemetry", "onboard-fwe"})
# Operator-only opt-in (``allow_cloud_telemetry``): the Connected Services portal simulator
# publishes as a cloud-telemetry vehicle and needs its certificate
# (docs/cs-portal-simulator-path-b.md § 3). The route never passes it.
CLOUD_TELEMETRY = "cloud-telemetry"

# ISO 3779 VIN: 17 characters, no I, O or Q. The thing is named by the VIN, and the
# device policy's ``-sim-*`` client-id resource relies on thing names holding no '-'.
_VIN_RE = re.compile(r"[A-HJ-NPR-Z0-9]{17}")
_CERT_ID_RE = re.compile(r"[0-9a-f]{64}")
MAX_MODEL_MANIFEST_NAME_LEN = 128

# The only fields a successful provision returns (spec D3).
RESULT_FIELDS = ("vehicleId", "hasCertificate", "certificateId", "modelManifestAssigned")


class ProvisionError(Exception):
    """A refusal or failure, with the HTTP status and a machine-readable ``reason``."""

    def __init__(self, status: int, reason: str, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message
        self.extra = extra

    def body(self) -> dict:
        return {"error": self.message, "reason": self.reason, **self.extra}


def _refuse(status: int, reason: str, message: str, **extra):
    raise ProvisionError(status, reason, message, **extra)


class _Deadline:
    """Stops an attempt before a write once it has run near the claim lease (spec D4).

    The route runs in Lambda (60 s timeout), far inside the lease. An operator process can
    stall for longer (a sleeping laptop, a suspended shell); past the lease another attempt
    may take its claim over, so the stalled one must not write a secret or a row after it.
    """

    def __init__(self, clock: Callable[[], float], budget_seconds: float):
        self._clock = clock
        self._end = clock() + budget_seconds

    def check(self) -> None:
        if self._clock() >= self._end:
            raise ProvisionError(
                502, "attempt_expired",
                "The attempt ran too long and stopped before writing. Try again.")


def _is_conditional_failure(exc: BaseException) -> bool:
    return isinstance(exc, ClientError) and _error_code(exc) == "ConditionalCheckFailedException"



# ── Reads ─────────────────────────────────────────────────────────────────────

def _load_vehicle(vehicles_table, vehicle_id: str) -> Optional[dict]:
    return vehicles_table.get_item(Key={"vehicleId": vehicle_id}, ConsistentRead=True).get("Item")


def _certificate_row(cert_table, vehicle_id: str) -> Optional[dict]:
    """The certificate row's identifying fields (metadata only), or None."""
    return cert_table.get_item(
        Key={"vehicleId": vehicle_id},
        ConsistentRead=True,
        ProjectionExpression="vehicleId, certificateArn",
    ).get("Item")


def _claim_of(vehicle: dict) -> Optional[dict]:
    claim = vehicle.get(CLAIM_ATTRIBUTE)
    return claim if isinstance(claim, dict) else None


def _claimed_at(claim: dict) -> Optional[int]:
    try:
        return int(claim.get("claimedAt"))
    except (TypeError, ValueError):
        return None


def _recorded_arns(claim: Optional[dict]) -> list:
    arns = (claim or {}).get("mintedCertificateArns") or []
    return [a for a in arns if _is_cert_arn(a)]


def resolve_model_manifest(vehicle: dict, requested, load_model_manifest: Callable,
                           require_decoder: bool = True) -> Optional[dict]:
    """The manifest to assign, or None when the vehicle already has one (spec D5).

    Mirrors POST /api/v1/vehicles: no default; the named manifest must have an ACTIVE
    version and, for an onboard vehicle (``require_decoder``), a ``decoderManifestRef``.
    """
    existing = vehicle.get("modelManifestName")
    if existing:
        if requested not in (None, "") and requested != existing:
            _refuse(409, "model_manifest_already_set",
                    f"This vehicle already uses model manifest {existing!r}; it is not changed here.")
        # The existing model must still be ACTIVE (spec 2026-12-07-retire-cms-fleet-model D2): a car on a
        # RETIRED or DRAFT-only model gets no certificate, onboard or cloud-telemetry.
        current = load_model_manifest(existing)
        if not current:
            _refuse(409, "model_manifest_not_active",
                    f"This vehicle's model manifest {existing!r} has no ACTIVE version. Move the "
                    "vehicle to an ACTIVE model before provisioning a certificate.")
        if require_decoder and not current.get("decoderManifestRef"):
            _refuse(409, "model_manifest_not_onboard",
                    f"This vehicle's model manifest {existing!r} has no decoderManifestRef, so it "
                    "can't be used for an onboard vehicle.")
        return None
    if requested in (None, ""):
        _refuse(400, "model_manifest_required",
                "This vehicle has no model manifest. Choose one (modelManifestName) to provision "
                "a certificate.")
    if not isinstance(requested, str) or len(requested) > MAX_MODEL_MANIFEST_NAME_LEN:
        _refuse(400, "invalid_model_manifest_name", "modelManifestName must be a string of at most "
                f"{MAX_MODEL_MANIFEST_NAME_LEN} characters.")
    manifest = load_model_manifest(requested)
    if not manifest:
        _refuse(400, "unknown_model_manifest",
                f"Model manifest {requested!r} was not found or has no ACTIVE version.")
    if require_decoder and not manifest.get("decoderManifestRef"):
        _refuse(400, "model_manifest_not_onboard",
                f"Model manifest {requested!r} has no decoderManifestRef, so it can't be used for an "
                "onboard vehicle.")
    return manifest


def _certificates_on_thing(iot, vin: str, vehicle_id: str) -> list:
    """Certificate ARNs on the vehicle's thing; refuses a thing this vehicle doesn't own."""
    thing = _describe_thing(iot, vin)
    if thing is None:
        return []
    bound = (thing.get("attributes") or {}).get("vehicleId")
    if bound and bound != vehicle_id:
        _refuse(409, "thing_bound_to_other_vehicle",
                "This vehicle's IoT thing is bound to another vehicle, so no certificate was issued.")
    principals = _thing_principals(iot, vin)
    if any(not _is_cert_arn(p) for p in principals):
        _refuse(409, "thing_has_other_principals",
                "This vehicle's IoT thing holds a principal that isn't a certificate, so no "
                "certificate was issued.")
    certs = [p for p in principals if _is_cert_arn(p)]
    if certs and not bound:
        _refuse(409, "thing_not_bound_to_vehicle",
                "This vehicle's IoT thing holds certificates but isn't bound to the vehicle "
                "(no vehicleId attribute), so no certificate was issued.")
    return certs


def _refuse_unrecorded(certs_on_thing: list, recorded: list) -> None:
    unrecorded = [c for c in certs_on_thing if c not in recorded]
    if unrecorded:
        _refuse(409, "unrecorded_certificate_on_thing",
                f"This vehicle's IoT thing already holds {len(unrecorded)} certificate(s) with no "
                "certificate record, so another one was not added. An administrator can inspect it "
                "with rotate_vehicle_certs.py --phase plan.")


def _check_secret_usable(sm, stage: str, vehicle_id: str) -> None:
    try:
        desc = sm.describe_secret(SecretId=secret_name(stage, vehicle_id))
    except Exception as exc:  # noqa: BLE001 - classified by error code
        if _error_code(exc) == "ResourceNotFoundException":
            return
        raise
    if desc.get("DeletedDate") is not None:
        _refuse(409, "secret_scheduled_for_deletion",
                "This vehicle's certificate secret is scheduled for deletion; an administrator must "
                "restore or remove it first.")



# ── The claim (spec D4) ───────────────────────────────────────────────────────

def _write_claim(vehicles_table, *, vehicle_id: str, attempt_id: str, now_s: int,
                 previous: Optional[dict], inherited: list, expected_fleet_id: Optional[str],
                 manifest: Optional[dict]) -> None:
    """Take the claim with one conditional write; assign the manifest in the same write.

    A compare-and-swap: with no claim on the row the write requires none; over a stale
    claim it requires that exact attempt id, an expired ``claimedAt`` and the same number
    of recorded certificates as the preflight read (the list only grows), so a stalled
    attempt that records a mint after that read makes the takeover fail instead of
    dropping the mint from the record. The new claim inherits the stale claim's recorded
    certificates, so they stay on record until retired.
    """
    names = {"#cp": CLAIM_ATTRIBUTE}
    values = {":claim": {"attemptId": attempt_id, "claimedAt": now_s,
                         "mintedCertificateArns": list(inherited)}}
    sets = ["#cp = :claim"]
    conditions = ["attribute_exists(vehicleId)"]
    if previous is None:
        conditions.append("attribute_not_exists(#cp)")
    else:
        names.update({"#aid": "attemptId", "#ca": "claimedAt", "#m": "mintedCertificateArns"})
        values.update({":old": previous.get("attemptId"), ":stale": now_s - CLAIM_LEASE_SECONDS})
        conditions.append("#cp.#aid = :old AND #cp.#ca < :stale")
        recorded_list = previous.get("mintedCertificateArns")
        if isinstance(recorded_list, list):
            values[":n"] = len(recorded_list)
            conditions.append("size(#cp.#m) = :n")
        else:
            conditions.append("attribute_not_exists(#cp.#m)")
    if expected_fleet_id is not None:
        names["#fid"] = "fleetId"
        values[":fid"] = expected_fleet_id
        conditions.append("#fid = :fid")
    if manifest is not None:
        names.update({"#mmn": "modelManifestName", "#mmv": "modelManifestVersion",
                      "#dmr": "decoderManifestRef", "#ua": "updatedAt"})
        values.update({":mmn": manifest["modelManifestName"],
                       ":mmv": manifest["modelManifestVersion"],
                       ":dmr": manifest.get("decoderManifestRef", ""),
                       ":ua": datetime.now(timezone.utc).replace(tzinfo=None).isoformat()})
        sets += ["#mmn = :mmn", "#mmv = :mmv", "#dmr = :dmr", "#ua = :ua"]
        if manifest.get("ecuConfigId"):
            names["#eci"] = "ecuConfigId"
            values[":eci"] = manifest["ecuConfigId"]
            sets.append("#eci = :eci")
        values[":nomm"] = ""
        conditions.append("(attribute_not_exists(#mmn) OR #mmn = :nomm)")
    try:
        vehicles_table.update_item(
            Key={"vehicleId": vehicle_id},
            UpdateExpression="SET " + ", ".join(sets),
            ConditionExpression=" AND ".join(conditions),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except Exception as exc:  # noqa: BLE001
        if not _is_conditional_failure(exc):
            raise
        current = _load_vehicle(vehicles_table, vehicle_id) or {}
        _refuse_if_claim_live(_claim_of(current), now_s)
        _refuse(409, "vehicle_changed",
                "The vehicle changed while the request was being checked. Try again.")


def _refuse_if_claim_live(claim: Optional[dict], now_s: int) -> None:
    if claim is None:
        return
    claimed_at = _claimed_at(claim)
    # A claim with no readable claimedAt is never treated as expired.
    if claimed_at is None or claimed_at >= now_s - CLAIM_LEASE_SECONDS:
        retry = CLAIM_LEASE_SECONDS if claimed_at is None else claimed_at + CLAIM_LEASE_SECONDS - now_s
        _refuse(409, "provisioning_in_progress",
                "A certificate is already being provisioned for this vehicle. Try again later.",
                retryAfterSeconds=max(int(retry), 1))


def _record_mint(vehicles_table, vehicle_id: str, attempt_id: str, cert_arn: str) -> None:
    vehicles_table.update_item(
        Key={"vehicleId": vehicle_id},
        UpdateExpression="SET #cp.#m = list_append(#cp.#m, :arn)",
        ConditionExpression="#cp.#aid = :aid",
        ExpressionAttributeNames={"#cp": CLAIM_ATTRIBUTE, "#m": "mintedCertificateArns",
                                  "#aid": "attemptId"},
        ExpressionAttributeValues={":arn": [cert_arn], ":aid": attempt_id},
    )


def _release_claim(vehicles_table, vehicle_id: str, attempt_id: str, log: Callable) -> None:
    try:
        vehicles_table.update_item(
            Key={"vehicleId": vehicle_id},
            UpdateExpression="REMOVE #cp",
            ConditionExpression="#cp.#aid = :aid",
            ExpressionAttributeNames={"#cp": CLAIM_ATTRIBUTE, "#aid": "attemptId"},
            ExpressionAttributeValues={":aid": attempt_id},
        )
    except Exception as exc:  # noqa: BLE001 - an unreleased claim expires on its own
        log(f"🔐 certificate claim not released for {vehicle_id}: {type(exc).__name__}")


# ── Retiring this flow's own certificates ─────────────────────────────────────

def _retire(iot, cert_arn: str, vin: str, sleep: Callable) -> None:
    """Detach, deactivate and delete one certificate this flow minted."""
    things = _principal_things(iot, cert_arn)
    if any(t != vin for t in things):
        _refuse(409, "credentials_not_owned",
                "A certificate minted for this vehicle is attached to another thing, so it was "
                "left in place.")
    for t in things:
        _ignore_not_found(iot.detach_thing_principal, thingName=t, principal=cert_arn)
    for policy_name in _attached_policies(iot, cert_arn):
        _ignore_not_found(iot.detach_policy, policyName=policy_name, target=cert_arn)
    _ignore_not_found(iot.update_certificate, certificateId=_cert_id(cert_arn), newStatus="INACTIVE")
    _retrying(iot.delete_certificate, ("DeleteConflictException",), sleep,
              certificateId=_cert_id(cert_arn))


def _settle(iot, cert_table, *, vehicle_id: str, vin: str, arns: list, sleep: Callable,
            log: Callable) -> Optional[ProvisionError]:
    """Retire every listed certificate except the one a certificate row names.

    Returns None when all are retired, else the first refusal (or a generic failure).
    """
    keep = (_certificate_row(cert_table, vehicle_id) or {}).get("certificateArn")
    problem = None
    for arn in arns:
        if arn == keep:
            continue
        try:
            _retire(iot, arn, vin, sleep)
        except ProvisionError as refusal:
            problem = problem or refusal
        except Exception as exc:  # noqa: BLE001
            log(f"🔐 could not retire certificate {_cert_id(arn)[:8]}... for {vehicle_id}: "
                f"{type(exc).__name__}")
            problem = problem or ProvisionError(
                502, "cleanup_failed",
                "A certificate from a failed attempt could not be retired. Try again in "
                f"{CLAIM_LEASE_SECONDS // 60} minutes.")
    return problem



# ── The flow ──────────────────────────────────────────────────────────────────

def _preflight(*, iot, sm, vehicles_table, cert_table, stage, vehicle_id, model_manifest_name,
               load_model_manifest, expected_fleet_id, now_s, allow_cloud_telemetry=False):
    """Every read-only check, in the order the refusals are documented (spec D3)."""
    if not isinstance(vehicle_id, str) or not vehicle_id:
        _refuse(400, "invalid_vehicle_id", "vehicleId is required.")
    vehicle = _load_vehicle(vehicles_table, vehicle_id)
    if vehicle is None:
        _refuse(404, "vehicle_not_found", f"Vehicle {vehicle_id} not found.")
    if expected_fleet_id is not None and vehicle.get("fleetId") != expected_fleet_id:
        _refuse(409, "vehicle_changed",
                "The vehicle changed while the request was being checked. Try again.")
    onboard = vehicle.get("dataSource") in ONBOARD_DATA_SOURCES
    if not onboard and not (allow_cloud_telemetry and vehicle.get("dataSource") == CLOUD_TELEMETRY):
        _refuse(409, "not_onboard",
                "Only onboard (vehicle-telemetry) vehicles get an IoT certificate.")
    vin = vehicle.get("vin")
    if not isinstance(vin, str) or not _VIN_RE.fullmatch(vin):
        _refuse(409, "invalid_vin",
                "This vehicle's VIN isn't a 17-character VIN, so it can't name an IoT thing.")
    if _certificate_row(cert_table, vehicle_id) is not None:
        _refuse(409, "already_has_certificate", "This vehicle already has an IoT certificate.")
    claim = _claim_of(vehicle)
    _refuse_if_claim_live(claim, now_s)
    manifest = resolve_model_manifest(vehicle, model_manifest_name, load_model_manifest,
                                      require_decoder=onboard)
    if any(t.get("thingName") != vin for t in list_things_with_vehicle_id(iot, vehicle_id)):
        _refuse(409, "vehicle_id_on_other_thing",
                "Another IoT thing already carries this vehicle's id, so no certificate was issued.")
    recorded = _recorded_arns(claim)
    _refuse_unrecorded(_certificates_on_thing(iot, vin, vehicle_id), recorded)
    _check_secret_usable(sm, stage, vehicle_id)
    return vehicle, vin, manifest, claim, recorded


def provision_vehicle_certificate(
    *,
    iot,
    sm,
    vehicles_table,
    cert_table,
    stage: str,
    vehicle_id: str,
    issue: Callable,
    load_model_manifest: Callable,
    model_manifest_name=None,
    expected_fleet_id: Optional[str] = None,
    allow_cloud_telemetry: bool = False,
    dry_run: bool = False,
    now: Callable[[], float] = time.time,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    new_attempt_id: Callable[[], str] = lambda: uuid.uuid4().hex,
    log: Callable = print,
) -> dict:
    """Issue a certificate for an existing onboard vehicle that has none (spec D1-D5).

    ``issue(vehicle_item, model_manifest, on_minted, checkpoint)`` is the writer. It must
    call ``on_minted(certificate_arn)`` right after minting, should call ``checkpoint()``
    before each later write (it raises once the attempt nears the claim lease), and on
    success set ``vehicle_item['hasCertificate'] = True`` and
    ``vehicle_item['certificateId']``.

    ``expected_fleet_id`` is the fleet the route checked a scoped caller against; the
    claim write refuses if the vehicle has left it. None for an unscoped caller.

    ``allow_cloud_telemetry`` also admits a cloud-telemetry vehicle (operator scripts only;
    the route never sets it). Its ``dataSource`` is not changed.

    Returns the ``RESULT_FIELDS`` dict, or with ``dry_run`` a plan of counts and names
    (no writes). Raises ``ProvisionError`` on every refusal and failure.
    """
    now_s = int(now())
    deadline = _Deadline(clock, CLAIM_LEASE_SECONDS - LEASE_MARGIN_SECONDS)
    vehicle, vin, manifest, claim, recorded = _preflight(
        iot=iot, sm=sm, vehicles_table=vehicles_table, cert_table=cert_table, stage=stage,
        vehicle_id=vehicle_id, model_manifest_name=model_manifest_name,
        load_model_manifest=load_model_manifest, expected_fleet_id=expected_fleet_id,
        now_s=now_s, allow_cloud_telemetry=allow_cloud_telemetry,
    )
    if dry_run:
        return {
            "vehicleId": vehicle_id,
            "vin": vin,
            "modelManifestToAssign": manifest["modelManifestName"] if manifest else None,
            "staleClaim": claim is not None,
            "certificatesToRetire": len(recorded),
        }

    attempt_id = new_attempt_id()
    _write_claim(vehicles_table, vehicle_id=vehicle_id, attempt_id=attempt_id, now_s=now_s,
                 previous=claim, inherited=recorded, expected_fleet_id=expected_fleet_id,
                 manifest=manifest)
    responsible = list(recorded)   # every certificate this claim must retire unless kept
    own = []                        # minted by this attempt
    succeeded = False
    try:
        problem = _settle(iot, cert_table, vehicle_id=vehicle_id, vin=vin, arns=recorded,
                          sleep=sleep, log=log)
        if problem is not None:
            raise problem
        if _certificate_row(cert_table, vehicle_id) is not None:
            _refuse(409, "already_has_certificate", "This vehicle already has an IoT certificate.")
        _refuse_unrecorded(_certificates_on_thing(iot, vin, vehicle_id), [])

        def on_minted(cert_arn: str) -> None:
            own.append(cert_arn)
            responsible.append(cert_arn)
            deadline.check()  # before the record, so the secret is never written late
            _record_mint(vehicles_table, vehicle_id, attempt_id, cert_arn)

        deadline.check()
        # The writer types the thing by model (SDV OTA D4): the manifest being assigned,
        # else the one the vehicle already has.
        vehicle_item = {
            "vehicleId": vehicle_id,
            "vin": vin,
            "modelManifestName": (manifest["modelManifestName"] if manifest
                                  else vehicle.get("modelManifestName")),
        }
        issue(vehicle_item, manifest, on_minted, deadline.check)
        certificate_id = vehicle_item.get("certificateId")
        # Success only when the writer reports it AND the certificate it names is the one
        # recorded through on_minted (so a writer that skips the hook can't succeed).
        if (vehicle_item.get("hasCertificate") is True and len(own) == 1
                and isinstance(certificate_id, str) and _CERT_ID_RE.fullmatch(certificate_id)
                and certificate_id == _cert_id(own[0])):
            succeeded = True
            return {
                "vehicleId": vehicle_id,
                "hasCertificate": True,
                "certificateId": certificate_id,
                "modelManifestAssigned": manifest["modelManifestName"] if manifest else None,
            }
        log(f"🔐 certificate issue failed for {vehicle_id} (minted {len(own)})")
        raise ProvisionError(502, "certificate_issue_failed",
                             "The certificate could not be issued. Try again.")
    finally:
        if succeeded:
            _release_claim(vehicles_table, vehicle_id, attempt_id, log)
        else:
            problem = _settle(iot, cert_table, vehicle_id=vehicle_id, vin=vin, arns=responsible,
                              sleep=sleep, log=log)
            if problem is None:
                _release_claim(vehicles_table, vehicle_id, attempt_id, log)
            else:
                # Keep the claim: it still records what must be retired, and the next attempt
                # after the lease retires it.
                log(f"🔐 certificate claim kept for {vehicle_id}: {problem.reason}")



# ── Operator path (spec D1, D7, D8) ───────────────────────────────────────────

def make_shared_helper_writer(*, iot, sm, cert_table, stage: str, log: Callable = print) -> Callable:
    """A writer with ``_issue_vehicle_certificate``'s sequence, built from shared helpers.

    For callers that can't import ``index.py`` (operator scripts). Same order and the
    same row: uniqueness check, mint, ``on_minted``, the secret, then
    ``post_mint_provision`` (thing + vehicleId attribute, re-check, scoped policy,
    EXCLUSIVE_THING, policy attach), then the metadata-only row. Pinned to the creation
    path by ``test_provision_vehicle_certificate.py``'s parity case. Like the creation
    path it never raises: a failure sets ``hasCertificate`` False. Unlike it, the error
    recorded is the exception's type only, never its text; it calls ``checkpoint`` before
    each write after the mint; and its row write never replaces an existing row.
    """

    def issue(vehicle_item: dict, model_manifest, on_minted: Optional[Callable],
              checkpoint: Optional[Callable] = None) -> None:
        def _checkpoint():
            if checkpoint is not None:
                checkpoint()

        try:
            vin = vehicle_item["vin"]
            vehicle_id = vehicle_item["vehicleId"]
            # SDV OTA D4: refuse a missing/invalid model thing type before any IoT call.
            thing_type_name = validate_thing_type_name(vehicle_item.get("modelManifestName"))
            check_vehicleid_unique(iot, vehicle_id, vin)
            minted = iot.create_keys_and_certificate(setAsActive=True)
            if on_minted is not None:
                on_minted(minted["certificateArn"])
            _checkpoint()
            secret_arn = store_material(
                sm,
                stage=stage,
                vehicle_id=vehicle_id,
                certificate_id=minted["certificateId"],
                certificate_pem=minted["certificatePem"],
                private_key=minted["keyPair"]["PrivateKey"],
            )
            _checkpoint()
            # The key was just stored for this car, so its simulators may use it.
            post_mint_provision(iot, stage, vin, vehicle_id, minted["certificateArn"],
                                thing_type_name=thing_type_name, sim_clients=True)
            stamp = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            item = {
                "vin": vin,
                "vehicleId": vehicle_id,
                "certificateId": minted["certificateId"],
                "certificateArn": minted["certificateArn"],
                "publicKey": minted["keyPair"]["PublicKey"],
                "thingName": vin,
                "policyName": SCOPED_POLICY_NAME,
                "status": "ACTIVE",
                "createdAt": stamp,
                "updatedAt": stamp,
                **row_fields(secret_arn, minted["certificateId"]),
            }
            if any(f in item for f in PLAINTEXT_ROW_FIELDS):
                raise AssertionError("plaintext field in certificate row")
            _checkpoint()
            # Never over another attempt's row (a stalled operator run, spec D4).
            cert_table.put_item(Item=item, ConditionExpression="attribute_not_exists(vehicleId)")
            vehicle_item["hasCertificate"] = True
            vehicle_item["certificateId"] = minted["certificateId"]
        except Exception as exc:  # noqa: BLE001 - mirrors the creation path: report, don't raise
            log(f"🔐 certificate issue failed for {vehicle_item.get('vehicleId')}: {type(exc).__name__}")
            vehicle_item["hasCertificate"] = False
            vehicle_item["certificateError"] = type(exc).__name__

    return issue


def make_model_manifest_loader(manifest_table) -> Callable:
    """``index._load_model_manifest`` over a given table: the highest ACTIVE version.

    Follows every scan page (the handler's copy reads one; the manifest table is small).
    """

    def _version_key(item):
        v = item.get("modelManifestVersion", "0")
        try:
            return (1, int(v))
        except (ValueError, TypeError):
            return (0, str(v))

    def load(name: str) -> Optional[dict]:
        kwargs = {"FilterExpression": "sk = :sk", "ExpressionAttributeValues": {":sk": f"MODEL#{name}"}}
        items = []
        for _ in range(100):
            resp = manifest_table.scan(**kwargs)
            items.extend(resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        else:
            raise RuntimeError("model-manifest scan ran past its page limit")
        active = [i for i in items if i.get("status") == "ACTIVE"]
        return max(active, key=_version_key) if active else None

    return load


def table_names(stage: str) -> dict:
    """The CMS tables this flow uses, by stage (deployment/stacks/storage_stack.py names)."""
    return {
        "vehicles": f"cms-{stage}-storage-vehicles",
        "certificates": f"cms-{stage}-storage-vehicle-certificates",
        "model_manifest": f"cms-{stage}-model-manifest",
    }


def provision_for_operator(session, *, stage: str, vehicle_id: str, model_manifest_name=None,
                           allow_cloud_telemetry: bool = False, dry_run: bool = False,
                           log: Callable = print) -> dict:
    """Provision through ``session`` (a ``boto3.Session``) with the shared-helper writer.

    The entry point for operator scripts, including CMS->ADP stage 2's live-tier roster.
    Raises ``ProvisionError`` exactly as the route does; a roster treats
    ``already_has_certificate`` as "keep".
    """
    names = table_names(stage)
    ddb = session.resource("dynamodb")
    iot = session.client("iot")
    sm = session.client("secretsmanager")
    cert_table = ddb.Table(names["certificates"])
    return provision_vehicle_certificate(
        iot=iot,
        sm=sm,
        vehicles_table=ddb.Table(names["vehicles"]),
        cert_table=cert_table,
        stage=stage,
        vehicle_id=vehicle_id,
        issue=make_shared_helper_writer(iot=iot, sm=sm, cert_table=cert_table, stage=stage, log=log),
        load_model_manifest=make_model_manifest_loader(ddb.Table(names["model_manifest"])),
        model_manifest_name=model_manifest_name,
        allow_cloud_telemetry=allow_cloud_telemetry,
        dry_run=dry_run,
        log=log,
    )
