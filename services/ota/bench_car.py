# SPDX-License-Identifier: Apache-2.0
"""SiL bench car: vehicle-registry row and ``vehicle-status`` LKS activation for a bench campaign's one VIN.

Issue ``2026-12-16-ota-sil-bench-car-d8``: D8 refuses an OTA offer until the car reports fresh install-rule signals,
which needs a registry row (so the campaign sync app sends the decoder manifest and state templates) and an active
``vehicle-status`` template. ``sil.create_bench_campaign`` calls ``register``; ``sil.bench_car_action`` calls
``session_watch_until``, ``activate`` and ``release``.

Every write is limited to ``MRBS*`` VINs and to rows carrying the SiL mark (``silBench``): a real car's registry row is
never overwritten or deleted. Activation and deactivation go through the commands Lambda's own
``state_template_command.prepare()`` (same template, check-in and HEALTHY checks) and write in its order: IoT
publish, command row, session item.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from botocore.exceptions import ClientError

BENCH_VIN_PREFIX = "MRBS"
BENCH_FLEET_ID = "sil-bench"
VEHICLE_STATUS_TEMPLATE = "vehicle-status"
RENEW_MARGIN_MS = 900_000   # activate renews when the session watches less than 15 minutes ahead
# Registry fields per bench model (as the T6.6 bench row).
BENCH_MODELS: dict[str, dict] = {
    "MERIDIAN-AZIMUTH": {"make": "Meridian", "model": "Azimuth", "vehicleType": "SUV", "fuelType": "electric",
                         "modelManifestVersion": "1", "dataSource": "vehicle-telemetry", "producer": "meridian"},
}


def _refused(code: str, message: str) -> Exception:
    from services.ota.sil import SilRefused  # noqa: PLC0415  (sil imports deps, not this module; avoid a cycle)
    return SilRefused(code, message)


def require_bench_vin(vin) -> str:
    """The VIN, or SilRefused NOT_BENCH_VIN unless it is a string starting ``MRBS``."""
    if not isinstance(vin, str) or not vin.startswith(BENCH_VIN_PREFIX) or not vin.isascii():
        raise _refused("NOT_BENCH_VIN", f"bench car VINs start {BENCH_VIN_PREFIX}")
    return vin


def _is_condition_failure(e: ClientError) -> bool:
    return e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


class DynamoBenchCar:
    """``OtaDeps.bench_car`` backed by the registry (pk ``vehicleId``), the two LKS tables, the commands table and
    ``iot-data``. ``settings`` is the LKS settings JSON the commands Lambda uses (``watchMaxSeconds``,
    ``checkinStaleSeconds``, ``commandTimeoutMs``)."""

    def __init__(self, vehicles, templates, vehicle_state, commands, iot_data, settings: dict):
        watch_max = settings.get("watchMaxSeconds") if isinstance(settings, dict) else None
        if isinstance(watch_max, bool) or not isinstance(watch_max, int) or watch_max < 1:
            raise RuntimeError("bench car: LKS settings need a positive integer watchMaxSeconds")
        self.vehicles, self.templates, self.vehicle_state = vehicles, templates, vehicle_state
        self.commands, self.iot_data, self.settings = commands, iot_data, settings
        self.watch_max_seconds = watch_max

    # ── registry ──
    def register(self, vin: str, model: str, campaign_id: str, expires_at_ms: int) -> None:
        require_bench_vin(vin)
        fields = BENCH_MODELS.get(model)
        if fields is None:
            raise _refused("NOT_BENCH_MODEL", f"model {model!r} is not a bench model")
        now_iso = datetime.now(timezone.utc).isoformat()
        item = {"vehicleId": vin, "vin": vin, "modelManifestName": model, **fields, "fleetId": BENCH_FLEET_ID,
                "status": "active", "enrollmentStatus": "ACTIVE", "silBench": True, "testVehicle": True,
                "silCampaignId": campaign_id,
                "silExpiresAtMs": expires_at_ms, "isDemoVehicle": True, "createdAt": now_iso, "updatedAt": now_iso}
        try:
            self.vehicles.put_item(Item=item, ConditionExpression="attribute_not_exists(vehicleId) OR silBench = :t",
                                   ExpressionAttributeValues={":t": True})
        except ClientError as e:
            if _is_condition_failure(e):
                raise _refused("BENCH_VIN_IN_USE", "VIN has a vehicle-registry row that is not a SiL bench row") from e
            raise

    # ── vehicle-status session ──
    def session_watch_until(self, vin: str) -> int | None:
        # Lazy, like state_template_command: ``_shared`` is a top-level package in the Lambda asset, so importing
        # it at module load would break every OTA route in a bundle without it, not just this one.
        from _shared import lks_items  # noqa: PLC0415
        item = self.vehicle_state.get_item(
            Key={lks_items.STATE_PK: vin, lks_items.STATE_SK: lks_items.session_sk(VEHICLE_STATUS_TEMPLATE)},
            ConsistentRead=True).get("Item") or {}
        w = item.get(lks_items.F_WATCH_UNTIL)
        if w is None or isinstance(w, bool):
            return None
        return int(w)

    def _prepare(self, body: dict, vin: str, now_ms: int):
        import state_template_command as stc  # noqa: PLC0415  (top-level module in the Lambda asset)
        result = stc.prepare(body, vehicle_id=vin, vin=vin, now_ms=now_ms, command_id=str(uuid.uuid4())[:12],
                             templates_table=self.templates, vehicle_state_table=self.vehicle_state,
                             settings=self.settings)
        if isinstance(result, stc.Refusal):
            return None, str((result.body or {}).get("error") or "refused")
        return result, None

    def _write(self, prepared) -> None:
        # The commands Lambda's order: publish, command row (idempotency guard), session item.
        self.commands.put_item(Item=prepared.command_row, ConditionExpression="attribute_not_exists(commandId)")
        self.vehicle_state.update_item(**prepared.session_update)

    def activate(self, vin: str, deactivate_after_s: int, now_ms: int) -> tuple[str, str | None]:
        require_bench_vin(vin)
        prepared, reason = self._prepare({"stateTemplate": VEHICLE_STATUS_TEMPLATE, "operation": "activate",
                                          "deactivateAfterSeconds": deactivate_after_s}, vin, now_ms)
        if prepared is None:
            return "WAITING", reason
        self.iot_data.publish(topic=prepared.topic, qos=1, payload=prepared.payload)
        self._write(prepared)
        return "ACTIVATED", None

    def unregister(self, vin: str, campaign_id: str) -> bool:
        """Delete the registry row only if it is the SiL row of this campaign. True when it was deleted."""
        require_bench_vin(vin)
        try:
            self.vehicles.delete_item(Key={"vehicleId": vin},
                                      ConditionExpression="silBench = :t AND silCampaignId = :cid",
                                      ExpressionAttributeValues={":t": True, ":cid": campaign_id})
        except ClientError as e:
            if not _is_condition_failure(e):
                raise
            return False
        return True

    def release(self, vin: str, campaign_id: str, now_ms: int) -> dict:
        """Delete this campaign's SiL registry row, then deactivate ``vehicle-status`` only if that row was this
        campaign's (review c1 S2: an older campaign's release never cuts a newer run's watch). The deactivate is
        best effort end to end (review c1 W2): any failure in prepare, publish or the writes leaves
        ``deactivated`` False; the watch then ends by itself at ``deactivateAfterSeconds``."""
        removed = self.unregister(vin, campaign_id)
        deactivated = False
        if removed:
            try:
                prepared, _ = self._prepare({"stateTemplate": VEHICLE_STATUS_TEMPLATE, "operation": "deactivate"},
                                            vin, now_ms)
                if prepared is not None:
                    self.iot_data.publish(topic=prepared.topic, qos=1, payload=prepared.payload)
                    self._write(prepared)
                    deactivated = True
            except Exception:  # noqa: BLE001  (best effort, see the docstring)
                deactivated = False
        return {"deactivated": deactivated, "registryRemoved": removed}
