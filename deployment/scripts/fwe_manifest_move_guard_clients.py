# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Real read-only AWS clients for the FWE manifest move guard (2c T3.1-2).

Spec: .kiro/specs/2026-12-01-fwe-per-model-manifests § D8

``build_clients(args)`` installs a session-level read-only guard, then
returns a ``_Clients`` object whose methods satisfy the guard's interface:

  moving_cars(model)              → list[{vin, liveTier, fuelType}]
  fallback_cars()                 → list[{vin, liveTier, fuelType}]
  current_signal_ids(vin)         → set[int]
  observed_signal_ids(vin, hours) → set[int]  (may be _CappedSet)
  target_signal_ids(model, target)→ set[int]
  powertrain(model)               → str

All AWS calls go through a single boto3.Session created after the guard.
The session-level guard (not the process guard) is used so the generator
process can still perform pointer writes through its own separate clients.
"""

from __future__ import annotations

import os
import sys
import time

import boto3
from boto3.dynamodb.conditions import Key

# ---------------------------------------------------------------------------
# sys.path: add repo root so relative imports of project modules work
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPTS_DIR, "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import readonly_guard  # noqa: E402
from fwe_model_manifest_content import load_config, signal_set  # noqa: E402

# Baseline decoder manifest name (spec D2 "FWE_BASELINE_DECODER_MANIFEST")
_BASELINE_REF = "cms-fleet-v3"

# DynamoDB item version suffix used for decoder manifest partitions
_DECODER_VERSION = "1"


class GuardReadError(RuntimeError):
    """Raised when a required field is unreadable from ECS task overrides.

    Example: a RUNNING fwe-agent task whose fwe-agent container carries no VEHICLE_NAME
    — the VIN is mandatory for the guard to evaluate the car's safety.
    """


# ---------------------------------------------------------------------------
# CappedSet — a set that records whether the 5 000-row cap was hit
# ---------------------------------------------------------------------------

class _CappedSet(set):
    """set subclass carrying a ``capped`` flag (observed_signal_ids cap)."""

    def __init__(self, iterable=(), *, capped: bool = False):
        super().__init__(iterable)
        self.capped = capped


# ---------------------------------------------------------------------------
# _Clients
# ---------------------------------------------------------------------------

class _Clients:
    """Read-only AWS client bundle for the move guard.

    All DynamoDB access goes through ``self._ddb`` (a boto3 DynamoDB resource).
    All ECS access goes through ``self._ecs`` (a boto3 ECS client).
    Both are built from a single boto3.Session.

    Model-manifest rows are scanned once per process and cached (spec D2).
    The signal catalog is scanned lazily and cached.
    """

    def __init__(
        self,
        stage: str,
        region: str,
        session: boto3.Session,
        config: dict,
    ):
        self._stage = stage
        self._region = region
        self._config = config
        self._ddb = session.resource("dynamodb", region_name=region)
        self._ecs = session.client("ecs", region_name=region)
        # Lazy caches — None means not yet loaded
        self._model_scan_cache: list | None = None    # all model-manifest rows
        self._catalog_cache: list | None = None        # all signal-catalog rows
        self._vehicles_scan_cache: dict | None = None  # vin → fuelType for all models (cached)
        self._running_vins_cache: set | None = None    # VINs from RUNNING fwe-agent tasks (cached)

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def moving_cars(self, model: str) -> list:
        """Return [{vin, liveTier, fuelType}] for every car on *model* that
        is either running a RUNNING fwe-agent ECS task or on the live-tier
        roster.

        Only the ``fwe-agent`` container's ``VEHICLE_NAME`` environment
        variable is read from DescribeTasks overrides; other env vars
        (which may carry credentials) are never read, stored, or logged.

        The vehicles Scan and ECS task listing are cached per instance so
        calling moving_cars for multiple models incurs only one Scan and one
        set of DescribeTasks calls (spec suggestion).

        Raises:
            GuardReadError: when a RUNNING fwe-agent task has an fwe-agent
                container with no VEHICLE_NAME — the VIN is mandatory for
                safety evaluation.
        """
        # Full vehicles scan (cached): {vin: {"fuelType": ..., "modelManifestName": ...}}
        all_vins = self._get_all_vehicle_vins()
        model_vins: dict[str, str | None] = {
            vin: info.get("fuelType")
            for vin, info in all_vins.items()
            if info.get("modelManifestName") == model
        }

        running_vins = self._get_running_vins()  # cached; raises GuardReadError if VIN-less task
        live_vins = self._get_live_vins()

        result: list[dict] = []
        for vin, fuel_type in model_vins.items():
            if vin in running_vins or vin in live_vins:
                result.append(
                    {
                        "vin": vin,
                        "liveTier": vin in live_vins,
                        "fuelType": fuel_type,
                    }
                )
        return result

    def fallback_cars(self) -> list:
        """Return [{vin, liveTier, fuelType}] for RUNNING or roster VINs that
        ride the baseline pointer because their vehicle data is incomplete:
        - vehicle row is missing from the vehicles scan, or
        - vehicle row has no modelManifestName, or
        - modelManifestName names a model with no ACTIVE row in model-manifest.

        These cars fall back to the baseline pointer (spec D2) and are evaluated
        against it in a baseline move even though no model explicitly maps to them.

        Raises:
            GuardReadError: same condition as moving_cars (VIN-less fwe-agent task).
        """
        all_vins = self._get_all_vehicle_vins()   # {vin: {"fuelType": ..., "modelManifestName": ...}}
        running_vins = self._get_running_vins()    # cached; raises GuardReadError if VIN-less task
        live_vins = self._get_live_vins()
        active_model_names: set[str] = {name for name, _ in self.active_model_refs()}

        result: list[dict] = []
        for vin in running_vins | live_vins:
            info = all_vins.get(vin)
            if info is None:
                # Vehicle row missing — baseline fallback
                result.append({"vin": vin, "liveTier": vin in live_vins, "fuelType": None})
                continue
            model_name = info.get("modelManifestName")
            if not model_name or model_name not in active_model_names:
                # No model or model not ACTIVE — baseline fallback
                result.append({
                    "vin": vin,
                    "liveTier": vin in live_vins,
                    "fuelType": info.get("fuelType"),
                })
        return result

    def current_signal_ids(self, vin: str) -> set:
        """Return set[int] of signal IDs the car's current manifest decodes.

        Follows D2: vehicle → model → highest ACTIVE version → decoderManifestRef
        → CURRENT_BUILD pointer → MANIFEST signalIds.  Fallback to baseline at
        any missing step.
        """
        sync_id = self._resolve_sync_id(vin)
        if not sync_id:
            return set()
        return self._manifest_signal_ids(sync_id)

    def observed_signal_ids(self, vin: str, hours: int = 24) -> set:
        """Return signal IDs seen in this car's telemetry over the last *hours*.

        Paginates the telemetry table newest-first (ScanIndexForward=False) and
        maps field names to signal IDs via the catalog's json_field column.
        Caps at 20 000 rows; returns a _CappedSet with capped=True if hit.
        """
        tel_table = self._ddb.Table(f"cms-{self._stage}-storage-telemetry")
        since_ms = int((time.time() - hours * 3600) * 1000)

        # Build json_field → signal_id from catalog (lazy)
        field_to_id = self._build_field_to_id()

        signal_ids: set[int] = set()
        total_rows = 0
        capped = False

        tel_kw: dict = {
            "KeyConditionExpression": (
                Key("vehicleId").eq(vin) & Key("timestamp").gte(since_ms)
            ),
            "ScanIndexForward": False,
        }
        while True:
            resp = tel_table.query(**tel_kw)
            rows = resp.get("Items", [])
            for row in rows:
                total_rows += 1
                for field_name in row:
                    if field_name in ("vehicleId", "timestamp", "tripId"):
                        continue
                    sid = field_to_id.get(field_name)
                    if sid is not None:
                        signal_ids.add(sid)
            if total_rows >= 20000:
                capped = True
                break
            if not resp.get("LastEvaluatedKey"):
                break
            tel_kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

        return _CappedSet(signal_ids, capped=capped)

    def target_signal_ids(self, model: str, target: str | None) -> set:
        """Return set[int] for the target manifest.

        target is a syncId string → MANIFEST signalIds.
        target == "local" → signal_set on live baseline rows + catalog + 901-909.
        target is None → empty set (guard called without --target / --target-local).
        """
        if target is None:
            return set()
        if target == "local":
            return self._local_signal_ids(model)
        return self._manifest_signal_ids(target)

    def powertrain(self, model: str) -> str:
        """Return the powertrain string for *model* from fwe_model_manifests.yaml."""
        models: dict = self._config.get("models", {})
        spec = models.get(model, {})
        return spec.get("powertrain", "UNKNOWN")

    def active_model_refs(self) -> list:
        """Return [(model_name, decoderManifestRef|None)] for all ACTIVE models.

        When multiple ACTIVE versions exist for a model, the highest version wins (spec D2).
        Required by run_guard_for_move (T3.2a) to determine which models move with a given base.
        """
        all_items = self._get_all_model_manifests()
        best: dict[str, dict] = {}  # model_name → highest-version ACTIVE item
        for item in all_items:
            sk = item.get("sk", "")
            if not sk.startswith("MODEL#"):
                continue
            if item.get("status") != "ACTIVE":
                continue
            model_name = sk[len("MODEL#"):]
            if model_name not in best or self._version_key(item) > self._version_key(best[model_name]):
                best[model_name] = item
        return [
            (name, item.get("decoderManifestRef") or None)
            for name, item in best.items()
        ]

    def has_published_pointer(self, ref: str) -> bool:
        """Return True if *ref* has a published CURRENT_BUILD pointer (spec D2).

        Required by run_guard_for_move (T3.2a) to identify models that fall back to the
        baseline (their decoderManifestRef exists but has no published pointer).
        """
        return self._pointer_sync_id(ref) is not None

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _get_all_vehicle_vins(self) -> dict:
        """Full vehicles table scan, cached per instance.

        Returns {vin: {"fuelType": ..., "modelManifestName": ...}}.
        One Scan serves all models (spec suggestion).
        """
        if self._vehicles_scan_cache is not None:
            return self._vehicles_scan_cache
        vehicles_table = self._ddb.Table(f"cms-{self._stage}-storage-vehicles")
        result: dict[str, dict] = {}
        kw: dict = {
            "ProjectionExpression": "vehicleId, #vn, fuelType, modelManifestName",
            "ExpressionAttributeNames": {"#vn": "vin"},
        }
        while True:
            resp = vehicles_table.scan(**kw)
            for item in resp.get("Items", []):
                vin = item.get("vin") or item.get("vehicleId")
                if vin:
                    result[str(vin)] = {
                        "fuelType": item.get("fuelType"),
                        "modelManifestName": item.get("modelManifestName"),
                    }
            if not resp.get("LastEvaluatedKey"):
                break
            kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        self._vehicles_scan_cache = result
        return result

    def _get_running_vins(self) -> set:
        """List RUNNING fwe-agent ECS tasks and extract VINs. Cached per instance.

        Raises:
            GuardReadError: when any RUNNING fwe-agent task's fwe-agent container
                has no VEHICLE_NAME — the VIN is mandatory for guard evaluation.
        """
        if self._running_vins_cache is not None:
            return self._running_vins_cache

        cluster = f"cms-{self._stage}-simulation"
        family = f"cms-{self._stage}-fwe-agent"
        running_vins: set[str] = set()
        task_arns: list[str] = []
        list_kw: dict = {
            "cluster": cluster,
            "family": family,
            "desiredStatus": "RUNNING",
        }
        while True:
            try:
                resp = self._ecs.list_tasks(**list_kw)
            except self._ecs.exceptions.ClusterNotFoundException:
                # Fresh deploy: phase-seeds runs before phase-services creates the
                # simulation cluster, so no fwe-agent task can be running. Any other
                # ECS error still propagates (fail closed). G15 rehearsal finding 10,
                # issues/2026-12-10-clean-deploy-sources-primary-stage-env/.
                self._running_vins_cache = running_vins
                return running_vins
            task_arns.extend(resp.get("taskArns", []))
            token = resp.get("nextToken")
            if not token:
                break
            list_kw["nextToken"] = token

        for i in range(0, len(task_arns), 100):
            batch = task_arns[i : i + 100]
            detail = self._ecs.describe_tasks(cluster=cluster, tasks=batch)
            for task in detail.get("tasks", []):
                if task.get("lastStatus") != "RUNNING":
                    continue
                container_overrides = task.get("overrides", {}).get("containerOverrides", [])
                for container in container_overrides:
                    if container.get("name") != "fwe-agent":
                        continue
                    # Read ONLY VEHICLE_NAME; never read, store, or log other env vars
                    found_vin: str | None = None
                    for env_entry in container.get("environment", []):
                        if env_entry.get("name") != "VEHICLE_NAME":
                            continue
                        raw = str(env_entry.get("value") or "")
                        if raw:
                            # Legacy VEHICLE_NAME carried a timestamp suffix separated by "-"
                            found_vin = raw.split("-")[0]
                        break
                    if found_vin is None:
                        raise GuardReadError(
                            f"RUNNING fwe-agent task {task.get('taskArn', '?')!r} "
                            f"fwe-agent container carries no VEHICLE_NAME"
                        )
                    running_vins.add(found_vin)
                    break  # found fwe-agent; skip remaining containers
                else:
                    # W-A: no fwe-agent container override seen → guard cannot determine VIN
                    raise GuardReadError(
                        f"RUNNING fwe-agent task {task.get('taskArn', '?')!r} "
                        f"has no fwe-agent container override"
                    )

        self._running_vins_cache = running_vins
        return running_vins

    def _get_live_vins(self) -> set:
        """Query the live-tier roster for VINs with state='live'. Not cached."""
        plan_table = self._ddb.Table(f"cms-{self._stage}-storage-live-plan")
        live_vins: set[str] = set()
        kw: dict = {"KeyConditionExpression": Key("planDate").eq("roster")}
        while True:
            resp = plan_table.query(**kw)
            for item in resp.get("Items", []):
                sk = str(item.get("sk", ""))
                if sk and not sk.startswith("#") and item.get("state") == "live":
                    live_vins.add(sk)
            if not resp.get("LastEvaluatedKey"):
                break
            kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return live_vins

    def _get_all_model_manifests(self) -> list:
        """Paginated Scan of cms-{stage}-model-manifest, cached per process (spec D2)."""
        if self._model_scan_cache is not None:
            return self._model_scan_cache
        table = self._ddb.Table(f"cms-{self._stage}-model-manifest")
        items: list = []
        kw: dict = {}
        while True:
            resp = table.scan(**kw)
            items.extend(resp.get("Items", []))
            if not resp.get("LastEvaluatedKey"):
                break
            kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        self._model_scan_cache = items
        return items

    @staticmethod
    def _version_key(item: dict):
        """Sort key for model manifest version: int compare with lex fallback."""
        v = item.get("modelManifestVersion", "0")
        try:
            return (1, int(v))
        except (ValueError, TypeError):
            return (0, str(v))

    def _resolve_sync_id(self, vin: str) -> str | None:
        """Resolve D2 chain: vin → model → ref → CURRENT_BUILD syncId.

        Returns the baseline syncId at any missing step.
        """
        # Vehicle row → modelManifestName
        vehicles_table = self._ddb.Table(f"cms-{self._stage}-storage-vehicles")
        v_item = vehicles_table.get_item(Key={"vehicleId": vin}).get("Item")
        model_name: str | None = v_item.get("modelManifestName") if v_item else None

        ref: str | None = None
        if model_name:
            all_items = self._get_all_model_manifests()
            active = [
                i for i in all_items
                if i.get("sk") == f"MODEL#{model_name}" and i.get("status") == "ACTIVE"
            ]
            if active:
                best = max(active, key=self._version_key)
                ref = best.get("decoderManifestRef") or None

        # Fall back to baseline if no ref resolved, or if the ref has no published pointer (spec D2: "<ref> not
        # published" is a fallback). Found on the first live run: every AZIMUTH car read an empty current set.
        if not ref:
            ref = _BASELINE_REF
        sync_id = self._pointer_sync_id(ref)
        if not sync_id and ref != _BASELINE_REF:
            sync_id = self._pointer_sync_id(_BASELINE_REF)
        return sync_id

    def _pointer_sync_id(self, base: str) -> str | None:
        """Return syncId from DECODER#{base}#1 / CURRENT_BUILD, or None."""
        dm_table = self._ddb.Table(f"cms-{self._stage}-decoder-manifest")
        item = dm_table.get_item(
            Key={"pk": f"DECODER#{base}#1", "sk": "CURRENT_BUILD"}
        ).get("Item")
        return (item or {}).get("syncId")

    def _manifest_signal_ids(self, sync_id: str) -> set:
        """Return set[int] from the MANIFEST item for *sync_id*."""
        dm_table = self._ddb.Table(f"cms-{self._stage}-decoder-manifest")
        item = dm_table.get_item(
            Key={"pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST"}
        ).get("Item")
        if not item:
            return set()
        ids = item.get("signalIds") or set()
        return {int(x) for x in ids}

    def _get_catalog(self) -> list:
        """Lazy-load the signal catalog from cms-{stage}-signal-catalog."""
        if self._catalog_cache is not None:
            return self._catalog_cache
        table = self._ddb.Table(f"cms-{self._stage}-signal-catalog")
        items: list = []
        kw: dict = {}
        while True:
            resp = table.scan(**kw)
            items.extend(resp.get("Items", []))
            if not resp.get("LastEvaluatedKey"):
                break
            kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        self._catalog_cache = items
        return items

    def _build_field_to_id(self) -> dict:
        """Build json_field → int(signal_id) lookup from the catalog."""
        catalog = self._get_catalog()
        return {
            item["json_field"]: int(item["signal_id"])
            for item in catalog
            if "signal_id" in item and "json_field" in item
        }

    def _local_signal_ids(self, model: str) -> set:
        """Compute target signal IDs from live baseline rows + catalog + 901-909."""
        dm_table = self._ddb.Table(f"cms-{self._stage}-decoder-manifest")

        # Fetch baseline SIGNAL_DECODER# rows
        baseline_rows: list = []
        kw: dict = {
            "KeyConditionExpression": (
                Key("pk").eq(f"DECODER#{_BASELINE_REF}#1")
                & Key("sk").begins_with("SIGNAL_DECODER#")
            )
        }
        while True:
            resp = dm_table.query(**kw)
            baseline_rows.extend(resp.get("Items", []))
            if not resp.get("LastEvaluatedKey"):
                break
            kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

        catalog = self._get_catalog()
        kept_rows, _drops = signal_set(model, catalog, baseline_rows, self._config)

        ids: set[int] = {int(r["signalId"]) for r in kept_rows if "signalId" in r}
        # DTC signals 901-909 are always added (not in SIGNAL_DECODER# rows)
        ids.update(range(901, 910))
        return ids


# ---------------------------------------------------------------------------
# build_clients
# ---------------------------------------------------------------------------

def build_clients(args) -> _Clients:
    """Install a session-level read-only guard then build live AWS clients.

    Uses ``readonly_guard.install(session)`` (plus ``install_on_client`` for each
    concrete client) rather than ``install_process_guard()``, so the guard covers
    only this session's clients — other sessions in the same process (e.g. a
    separate boto3 client used for pointer writes) remain unaffected.

    Args:
        args: argparse.Namespace with optional .stage and .region attributes.

    Returns:
        _Clients instance backed by one boto3.Session.
    """
    stage = getattr(args, "stage", None) or os.environ.get("DEPLOYMENT_STAGE", "staging")
    region = getattr(args, "region", None) or os.environ.get("AWS_DEFAULT_REGION", "us-west-2")

    session = boto3.Session(profile_name=getattr(args, "profile", None), region_name=region)
    # Install the session-level guard BEFORE creating any clients from this session.
    # This does NOT install the process guard, so other sessions remain writable.
    readonly_guard.install(session)
    config = load_config()
    clients = _Clients(stage, region, session, config)
    # Also guard each concrete client so the guard fires even inside a Stubber context.
    readonly_guard.install_on_client(clients._ddb.meta.client)
    readonly_guard.install_on_client(clients._ecs)
    return clients
