# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Remove a vehicle's IoT credentials when the vehicle is deleted.

Issue ``issues/2026-10-05-vehicle-delete-leaves-iot-keys``: the vehicle DELETE
route removed the vehicle row but left its certificate row, its ACTIVE IoT
certificate, its thing and its ``cms/{stage}/vehicle-cert/{vehicleId}`` secret,
so a deleted vehicle could still connect.

``remove_vehicle_credentials`` runs BEFORE the route deletes anything else, so a
failure leaves the vehicle in place and the delete can be retried. Every step
treats "already gone" as done, so a retry after a partial failure finishes the
job.

What is removed:

* the certificate recorded in the certificate row, and every certificate on
  this vehicle's thing (a thing can hold a superseded certificate from an
  earlier mint, or the old one mid-rotation);
* the thing, when its ``vehicleId`` attribute is this vehicle's id;
* the secret (force-deleted, so a vehicle re-created with the same id can write
  it again at once);
* the certificate row (partition key ``vehicleId``).

What is refused (``CredentialsNotOwned``, nothing removed; its ``reason`` says
which):

* ``credentials_not_owned``: a certificate is also attached to a thing that is
  not this vehicle's. Deactivating it would cut off another vehicle.
* ``thing_not_bound_to_vehicle``: the VIN thing has no ``vehicleId`` attribute
  and holds certificates, so whose they are is unknown (bind it with
  ``migrate_iot_vin_binding.py`` and retry). Refused with or without a
  certificate row; without a row the delete used to succeed and leave the
  thing's ACTIVE certificate behind.
* ``thing_has_other_principals``: the vehicle's thing holds a principal that is
  not a certificate, which would make the thing delete fail after the
  certificates were already gone.

The only certificate status this module ever sets is ``INACTIVE``.
"""

from __future__ import annotations

import time
from typing import Callable, Optional

from iot_device_policy import collect_pages
from vehicle_cert_store import secret_name

# Paging bounds. A vehicle's thing holds one or two certificates and a
# certificate one policy; these caps only stop a misbehaving response.
_PRINCIPAL_MAX_PAGES = 20
_POLICY_MAX_PAGES = 20

# DetachThingPrincipal and DetachPolicy are eventually consistent: a delete
# right after them can fail with DeleteConflictException (certificate) or
# InvalidRequestException (thing with principals still attached).
_RETRY_ATTEMPTS = 6
_RETRY_DELAY_SECONDS = 1.0

_NOT_FOUND = ("ResourceNotFoundException",)


class CredentialsNotOwned(Exception):
    """Removing a credential linked to this vehicle could cut off something else.

    ``reason`` is one of:

    * ``credentials_not_owned``: a certificate is also attached to another vehicle's
      thing;
    * ``thing_not_bound_to_vehicle``: the vehicle's thing (named by its VIN) carries no
      ``vehicleId`` attribute and holds the vehicle's certificate (an un-migrated
      thing; ``migrate_iot_vin_binding.py`` sets the attribute);
    * ``thing_has_other_principals``: the vehicle's thing holds a principal that is not
      a certificate, which this module does not remove, so the thing could not be
      deleted after its certificates were.
    """

    def __init__(self, message: str, reason: str = "credentials_not_owned"):
        super().__init__(message)
        self.reason = reason


def _error_code(exc: BaseException) -> Optional[str]:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        return (response.get("Error") or {}).get("Code")
    return None


def _cert_id(cert_arn: str) -> str:
    return cert_arn.rsplit("/", 1)[-1]


def _is_cert_arn(principal) -> bool:
    return isinstance(principal, str) and ":cert/" in principal


def _describe_thing(iot, thing_name: str) -> Optional[dict]:
    try:
        return iot.describe_thing(thingName=thing_name)
    except Exception as exc:  # noqa: BLE001 - classified by error code
        if _error_code(exc) in _NOT_FOUND:
            return None
        raise


def _thing_principals(iot, thing_name: str) -> list:
    return collect_pages(
        iot.list_thing_principals, "principals",
        max_pages=_PRINCIPAL_MAX_PAGES, thingName=thing_name,
    )


def _principal_things(iot, cert_arn: str) -> list:
    try:
        return collect_pages(
            iot.list_principal_things, "things",
            max_pages=_PRINCIPAL_MAX_PAGES, principal=cert_arn,
        )
    except Exception as exc:  # noqa: BLE001
        if _error_code(exc) in _NOT_FOUND:
            return []
        raise


def _attached_policies(iot, cert_arn: str) -> list:
    """Every policy name attached to the certificate (``marker`` paging, bounded)."""
    names: list = []
    seen: set = set()
    kwargs: dict = {"target": cert_arn}
    for _ in range(_POLICY_MAX_PAGES):
        try:
            resp = iot.list_attached_policies(**kwargs)
        except Exception as exc:  # noqa: BLE001
            if _error_code(exc) in _NOT_FOUND:
                return names
            raise
        page = resp.get("policies", [])
        if not isinstance(page, list):
            raise RuntimeError("list_attached_policies returned a non-list; refusing to trust it")
        names.extend(p["policyName"] for p in page)
        marker = resp.get("nextMarker")
        if marker is None or marker == "":
            return names
        if not isinstance(marker, str) or marker in seen:
            raise RuntimeError("list_attached_policies returned a bad or repeated marker")
        seen.add(marker)
        kwargs = {"target": cert_arn, "marker": marker}
    raise RuntimeError("list_attached_policies ran past its page limit")


def _ignore_not_found(call: Callable, **kwargs) -> None:
    try:
        call(**kwargs)
    except Exception as exc:  # noqa: BLE001
        if _error_code(exc) not in _NOT_FOUND:
            raise


def _retrying(call: Callable, retry_codes: tuple, sleep: Callable, **kwargs) -> None:
    """Call, treating not-found as done and retrying the codes eventual consistency causes."""
    for attempt in range(_RETRY_ATTEMPTS):
        try:
            call(**kwargs)
            return
        except Exception as exc:  # noqa: BLE001
            code = _error_code(exc)
            if code in _NOT_FOUND:
                return
            if code in retry_codes and attempt < _RETRY_ATTEMPTS - 1:
                sleep(_RETRY_DELAY_SECONDS)
                continue
            raise


def remove_vehicle_credentials(
    iot,
    sm,
    cert_table,
    *,
    stage: str,
    vehicle_id: str,
    vin: Optional[str],
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Deactivate and delete the vehicle's certificates, delete its thing, secret and row.

    Raises ``CredentialsNotOwned`` (before changing anything) when a certificate is
    bound to a thing that is not this vehicle's, or the vehicle's thing holds a
    principal that is not a certificate; its ``reason`` says which. Any AWS error other than "not found" propagates;
    the caller must then leave the vehicle in place.

    Returns counts only (no identifiers), for the route's log line.
    """
    if not isinstance(vehicle_id, str) or not vehicle_id:
        raise ValueError("vehicle_id is required")

    row = cert_table.get_item(Key={"vehicleId": vehicle_id}, ConsistentRead=True).get("Item") or {}
    thing_name = row.get("thingName") or vin or None

    thing = _describe_thing(iot, thing_name) if thing_name else None
    owns_thing = bool(
        thing is not None
        and (thing.get("attributes") or {}).get("vehicleId") == vehicle_id
    )

    # A VIN thing bound to no vehicle: refuse while it holds certificates, row or
    # no row (review cycle 2, S2). A certificate also on another thing is the
    # stronger reason: binding this thing wouldn't make the delete safe (S1).
    if thing is not None and not owns_thing and not (thing.get("attributes") or {}).get("vehicleId"):
        held = [p for p in _thing_principals(iot, thing_name) if _is_cert_arn(p)]
        if held:
            # The row's certificate counts too (review cycle 3, S1): if it is on
            # another thing, binding this one wouldn't make the delete safe either.
            to_check = set(held)
            if _is_cert_arn(row.get("certificateArn")):
                to_check.add(row["certificateArn"])
            shared = any(t != thing_name for p in sorted(to_check) for t in _principal_things(iot, p))
            raise CredentialsNotOwned(
                f"the VIN thing is not bound to a vehicle and holds {len(held)} certificate(s)",
                "credentials_not_owned" if shared else "thing_not_bound_to_vehicle",
            )

    cert_arns: set = set()
    if _is_cert_arn(row.get("certificateArn")):
        cert_arns.add(row["certificateArn"])
    if owns_thing:
        principals = _thing_principals(iot, thing_name)
        others = [p for p in principals if not _is_cert_arn(p)]
        if others:
            raise CredentialsNotOwned(
                f"the vehicle's thing holds {len(others)} principal(s) that are not certificates",
                "thing_has_other_principals",
            )
        cert_arns.update(principals)

    # Check every certificate before changing any of them.
    bound_things: dict = {}
    for cert_arn in sorted(cert_arns):
        things = _principal_things(iot, cert_arn)
        foreign = [t for t in things if not (owns_thing and t == thing_name)]
        if foreign:
            # An unbound VIN thing holding certificates was refused above, so any
            # thing left here belongs to another vehicle.
            raise CredentialsNotOwned(
                f"certificate {_cert_id(cert_arn)[:8]}... is attached to "
                f"{len(foreign)} thing(s) that are not this vehicle's",
                "credentials_not_owned",
            )
        bound_things[cert_arn] = things

    for cert_arn in sorted(cert_arns):
        for t in bound_things[cert_arn]:
            _ignore_not_found(iot.detach_thing_principal, thingName=t, principal=cert_arn)
        for policy_name in _attached_policies(iot, cert_arn):
            _ignore_not_found(iot.detach_policy, policyName=policy_name, target=cert_arn)
        _ignore_not_found(
            iot.update_certificate, certificateId=_cert_id(cert_arn), newStatus="INACTIVE",
        )
        _retrying(
            iot.delete_certificate, ("DeleteConflictException",), sleep,
            certificateId=_cert_id(cert_arn),
        )

    if owns_thing:
        _retrying(
            iot.delete_thing, ("InvalidRequestException", "DeleteConflictException"), sleep,
            thingName=thing_name,
        )

    _ignore_not_found(
        sm.delete_secret,
        SecretId=secret_name(stage, vehicle_id),
        ForceDeleteWithoutRecovery=True,
    )

    if row:
        cert_table.delete_item(Key={"vehicleId": vehicle_id})

    return {
        "certificates": len(cert_arns),
        "thing": 1 if owns_thing else 0,
        "thingLeftInPlace": 1 if (thing is not None and not owns_thing) else 0,
        "row": 1 if row else 0,
    }
