"""Test helpers for the precomputed Fleet Intelligence views.

Issue 2026-10-06-fi-lifecycle-cache-fleet-scale. The routes read views that the
scheduled refresh publishes; these helpers build those views with the REAL
builders in ``index`` (``_lifecycle_views``, ``_series_views``, ``_cpm_views``)
and ``lifecycle_cache.publish``, against an in-memory S3, so a route test reads
exactly what production would have written.
"""
from __future__ import annotations

import datetime
import gzip
import io
import json
from contextlib import ExitStack
from decimal import Decimal
from typing import Any
from unittest.mock import patch

from services.fleet_intelligence import index, lifecycle, lifecycle_cache


class NoSuchKey(Exception):
    """Shaped like botocore's ClientError for a missing key."""

    def __init__(self):
        super().__init__("NoSuchKey")
        self.response = {"Error": {"Code": "NoSuchKey"}}


class FakeS3:
    """In-memory S3: objects keyed by (bucket, key); records every get and put."""

    def __init__(self, objects: dict | None = None, fail_get: Exception | None = None):
        self.objects: dict[tuple[str, str], bytes] = dict(objects or {})
        self.fail_get = fail_get
        self.fail_put_on: str | None = None   # substring of a key whose put raises
        self.gets: list[tuple[str, str]] = []
        self.puts: list[tuple[str, str]] = []
        self.lists: list[tuple[str, str, str | None]] = []
        self.deletes: list[tuple[str, str]] = []

    def get_object(self, Bucket, Key):
        self.gets.append((Bucket, Key))
        if self.fail_get is not None:
            raise self.fail_get
        if (Bucket, Key) not in self.objects:
            raise NoSuchKey()
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        if self.fail_put_on is not None and self.fail_put_on in Key:
            raise RuntimeError("SlowDown")
        self.puts.append((Bucket, Key))
        self.objects[(Bucket, Key)] = Body

    page_size = 1000          # S3's own page size; tests lower it to exercise paging
    fail_delete: Exception | None = None

    def list_objects_v2(self, Bucket, Prefix="", Delimiter=None, ContinuationToken=None, MaxKeys=1000):
        """S3 ListObjectsV2 over the in-memory objects: keys and common prefixes, paged."""
        self.lists.append((Bucket, Prefix, Delimiter))
        entries: list[tuple[str, str]] = []   # (sort key, "K:"key | "P:"prefix)
        seen_prefixes: set[str] = set()
        for (b, key) in sorted(self.objects):
            if b != Bucket or not key.startswith(Prefix):
                continue
            rest = key[len(Prefix):]
            if Delimiter and Delimiter in rest:
                common = Prefix + rest.split(Delimiter, 1)[0] + Delimiter
                if common not in seen_prefixes:
                    seen_prefixes.add(common)
                    entries.append((common, "P:" + common))
            else:
                entries.append((key, "K:" + key))
        # Continuation is by key, as in S3: resume after the last entry returned, so
        # deleting already-listed keys between pages does not skip any.
        after = ContinuationToken or ""
        size = min(MaxKeys, self.page_size)
        remaining = [e for e in entries if e[0] > after]
        page = remaining[:size]
        more = len(remaining) > size
        out: dict = {
            "Contents": [{"Key": e[2:]} for _, e in page if e.startswith("K:")],
            "CommonPrefixes": [{"Prefix": e[2:]} for _, e in page if e.startswith("P:")],
            "IsTruncated": more,
        }
        if more:
            out["NextContinuationToken"] = page[-1][0]
        return out

    def delete_objects(self, Bucket, Delete):
        if self.fail_delete is not None:
            raise self.fail_delete
        keys = [o["Key"] for o in Delete["Objects"]]
        assert len(keys) <= 1000, "S3 DeleteObjects takes at most 1000 keys"
        for key in keys:
            self.deletes.append((Bucket, key))
            self.objects.pop((Bucket, key), None)
        return {"Deleted": [{"Key": k} for k in keys]}

    # -- inspection -------------------------------------------------------
    def generations(self, window: int) -> list[str]:
        """Every generation under the lifecycle/series root for ``window``, sorted."""
        bucket, prefix = lifecycle_cache.views_root(window)
        return sorted({
            key[len(prefix):].split("/", 1)[0]
            for (b, key) in self.objects
            if b == bucket and key.startswith(prefix) and "/" in key[len(prefix):]
        })

    def cost_generations(self, window: int) -> list[str]:
        """Every generation under the CPM cost root for ``window``, sorted."""
        root = lifecycle_cache.cost_views_root(window)
        if root is None:
            return []
        bucket, prefix = root
        return sorted({
            key[len(prefix):].split("/", 1)[0]
            for (b, key) in self.objects
            if b == bucket and key.startswith(prefix) and "/" in key[len(prefix):]
        })

    def manifest(self, window: int) -> dict[str, Any] | None:
        """The lifecycle/series manifest for ``window``."""
        bucket, prefix = lifecycle_cache.views_root(window)
        raw = self.objects.get((bucket, prefix + "manifest.json"))
        return None if raw is None else json.loads(raw)

    def cost_manifest(self, window: int) -> dict[str, Any] | None:
        """The CPM cost manifest for ``window``."""
        root = lifecycle_cache.cost_views_root(window)
        if root is None:
            return None
        bucket, prefix = root
        raw = self.objects.get((bucket, prefix + "manifest.json"))
        return None if raw is None else json.loads(raw)

    def view(self, window: int, kind: str, name: str) -> dict[str, Any] | None:
        """A lifecycle/series view object for the current generation of ``window``."""
        manifest = self.manifest(window)
        if manifest is None:
            return None
        bucket, prefix = lifecycle_cache.views_root(window)
        raw = self.objects.get(
            (bucket, f"{prefix}{manifest['generation']}/{kind}/{name}.json.gz")
        )
        return None if raw is None else json.loads(gzip.decompress(raw))

    def cost_view(self, window: int, kind: str, name: str) -> dict[str, Any] | None:
        """A CPM view object for the current generation of the cost root."""
        manifest = self.cost_manifest(window)
        if manifest is None:
            return None
        root = lifecycle_cache.cost_views_root(window)
        if root is None:
            return None
        bucket, prefix = root
        raw = self.objects.get(
            (bucket, f"{prefix}{manifest['generation']}/{kind}/{name}.json.gz")
        )
        return None if raw is None else json.loads(gzip.decompress(raw))

    def put_view(self, window: int, kind: str, name: str, payload: dict[str, Any]) -> None:
        """Overwrite one lifecycle/series view of the current generation (for tamper tests)."""
        manifest = self.manifest(window)
        bucket, prefix = lifecycle_cache.views_root(window)
        self.objects[(bucket, f"{prefix}{manifest['generation']}/{kind}/{name}.json.gz")] = (
            gzip.compress(json.dumps(payload).encode())
        )

    def put_cost_view(self, window: int, kind: str, name: str, payload: dict[str, Any]) -> None:
        """Overwrite one CPM cost view of the current generation (for tamper tests)."""
        manifest = self.cost_manifest(window)
        root = lifecycle_cache.cost_views_root(window)
        if root is None or manifest is None:
            return
        bucket, prefix = root
        self.objects[(bucket, f"{prefix}{manifest['generation']}/{kind}/{name}.json.gz")] = (
            gzip.compress(json.dumps(payload).encode())
        )

    def put_manifest(self, window: int, manifest: dict[str, Any]) -> None:
        bucket, prefix = lifecycle_cache.views_root(window)
        self.objects[(bucket, prefix + "manifest.json")] = json.dumps(manifest).encode()

    def put_cost_manifest(self, window: int, manifest: dict[str, Any]) -> None:
        """Write a CPM cost manifest to the cost root."""
        root = lifecycle_cache.cost_views_root(window)
        if root is None:
            return
        bucket, prefix = root
        self.objects[(bucket, prefix + "manifest.json")] = json.dumps(manifest).encode()


class FakeVehiclesDDB:
    """``boto3.resource('dynamodb')`` stand-in: BatchGetItem and Table().get_item from ``vehicles``."""

    def __init__(self, vehicles: dict[str, dict] | None = None, unprocessed_rounds: int = 0):
        self.vehicles = vehicles or {}
        self.unprocessed_rounds = unprocessed_rounds
        self.calls: list[list[str]] = []

    def _item(self, vehicle_id: str) -> dict:
        v = self.vehicles.get(vehicle_id)
        if v is None:
            v = {"vehicleId": vehicle_id, "purchasePrice": Decimal("60000"), "make": "Meridian",
                 "model": "Range", "year": 2023, "provenance": "simulated"}
        return v

    def Table(self, name):  # noqa: N802 — boto3 name
        outer = self

        class _T:
            def get_item(self, Key):
                return {"Item": outer._item(Key["vehicleId"])}

        return _T()

    def batch_get_item(self, RequestItems):
        table = next(iter(RequestItems))
        keys = [k["vehicleId"] for k in RequestItems[table]["Keys"]]
        self.calls.append(keys)
        if self.unprocessed_rounds > 0:
            self.unprocessed_rounds -= 1
            return {"Responses": {table: []}, "UnprocessedKeys": RequestItems}
        return {"Responses": {table: [self._item(k) for k in keys]}}


def _snapshot_from_rows(
    cost_rows: list[dict],
    computed_at: datetime.datetime,
    window_months: int,
) -> dict:
    """Build a snapshot dict from camelCase cost rows (for test infrastructure).

    Uses 1.5× fleet-mean arithmetic to derive test outlier rows (identical logic
    to the old _cpm_outliers, moved here purely for the test layer).  Production
    outliers come from the ADP view flag; this helper exists only so
    ``publish_views`` can populate the FakeS3 snapshot without a live Athena call.
    """
    from services.fleet_intelligence import cpm as _cpm

    # Derive snake_case monthly rows from camelCase cost rows.
    monthly: list[dict] = []
    for r in cost_rows:
        fid = r.get("fleetId") or ""
        try:
            maint = float(r.get("maintenanceCost") or 0.0)
            fuel = float(r.get("fuelCost") or 0.0)
            miles = float(r.get("totalMiles") or 0.0)
        except (TypeError, ValueError):
            continue  # skip malformed rows in test infrastructure
        total = maint + fuel
        cpm_val = total / miles if miles > 0 else None
        monthly.append({
            "vin": r.get("vin", f"VIN-{r.get('vehicleId', '')}"),
            "vehicle_id": r.get("vehicleId", ""),
            "fleet_id": fid,
            "year_month": r.get("yearMonth", ""),
            "make": r.get("make", "Meridian"),
            # Every monthly row carries model (cost_views.MODEL_FIELD); without it
            # the refresh would ask ADP for a new snapshot.
            "model": r.get("model", "Range"),
            "energy_cost": fuel,
            "maintenance_cost": maint,
            "lease_cost": float(r.get("leaseCost") or 0.0),
            "insurance_cost": float(r.get("insuranceCost") or 0.0),
            "total_cost": total,
            "cost_per_mile": cpm_val,
            "miles": miles,
            "provenance": r.get("provenance", "simulated"),
        })

    # Derive outlier rows via 1.5× fleet-mean (test approximation of ADP view).
    outliers: list[dict] = []
    try:
        vehicle_result = _cpm.group_cpm_by(cost_rows, group_by="vehicle")
        cpms = [row["cpm"] for row in vehicle_result["data"] if row["cpm"] > 0]
        mean = sum(cpms) / len(cpms) if cpms else 0.0
        threshold = mean * 1.5
        outlier_vids = {row["group"] for row in vehicle_result["data"] if row["cpm"] > threshold}
        # Find the latest year_month across all monthly rows.
        months = sorted({r.get("year_month", "") for r in monthly if r.get("year_month")})
        data_month = months[-1] if months else ""
        for vid in outlier_vids:
            # Use the last month for this vehicle as year_month.
            veh_monthly = [r for r in monthly if r.get("vehicle_id") == vid]
            if not veh_monthly:
                continue
            veh_months = sorted({r.get("year_month", "") for r in veh_monthly if r.get("year_month")})
            ym = veh_months[-1] if veh_months else data_month
            fid = next((r["fleet_id"] for r in veh_monthly if r.get("fleet_id")), "")
            veh_cpm_rows = [r for row in vehicle_result["data"] if row["group"] == vid for r in [row]]
            if not veh_cpm_rows:
                continue
            this_cpm = float(veh_cpm_rows[0]["cpm"])
            outliers.append({
                "vin": f"VIN-{vid}",
                "vehicle_id": vid,
                "fleet_id": fid,
                "year_month": ym,
                "cost_per_mile": this_cpm,
                "own_mean": mean,
                "cohort_median": mean,
                "ratio_own": this_cpm / mean if mean > 0 else 0.0,
                "ratio_cohort": this_cpm / mean if mean > 0 else 0.0,
                "method": "test-1.5x",
                "provenance": "simulated",
                "flag": "total",
            })
    except Exception:  # noqa: BLE001 — best-effort for test data
        pass

    months_all = sorted({r.get("year_month", "") for r in monthly if r.get("year_month")})
    data_month = months_all[-1] if months_all else ""

    return {
        "schemaVersion": 1,
        "readAt": computed_at.isoformat(),
        "windowMonths": window_months,
        "dataMonth": data_month,
        "monthly": monthly,
        "outliers": outliers,
        # Spec 2026-10-27-fi-energy-tab D3: a snapshot without this key needs a
        # refresh; the cost-only fixtures carry an empty energy list.
        "energy": [],
    }


def put_snapshot(
    s3: FakeS3,
    snapshot: dict,
    window_months: int,
) -> None:
    """Write a pre-built snapshot dict into the FakeS3 (for test setup)."""
    import gzip as _gzip
    import json as _json
    from services.fleet_intelligence import cost_views

    bucket = cost_views._snapshot_bucket()
    prefix = cost_views._snapshot_prefix()
    key = cost_views._snapshot_key(prefix, window_months)
    s3.objects[(bucket, key)] = _gzip.compress(_json.dumps(snapshot).encode())


def publish_views(
    s3: FakeS3,
    cost_rows: list[dict] | None,
    tire_rows: list[dict] | None = None,
    *,
    computed_at: datetime.datetime,
    cost_window_rows: list[dict] | None = None,
    vehicles: dict[str, dict] | None = None,
    ddb: "FakeVehiclesDDB | None" = None,
    read_failure: BaseException | None = None,
    finished_at: datetime.datetime | None = None,
    snapshot: dict | None = None,
) -> dict[str, Any]:
    """Run the real refresh (``index._rebuild_views``) with the Athena reads stubbed.

    G6-D2: pre-populates the FakeS3 with a cost snapshot so ``_rebuild_views``
    can build CPM views without a live Athena call.  If ``snapshot`` is not
    provided, one is derived from ``cost_window_rows`` (or ``cost_rows``).

    ``cost_rows`` are the lifecycle-window rows.  Needs ATHENA_OUTPUT_LOC and both
    window env vars set.  ``utcnow`` returns ``computed_at`` at the start of the
    refresh and ``finished_at`` (default ``computed_at``) afterwards.
    """
    clock = iter([computed_at])

    def _utcnow() -> datetime.datetime:
        return next(clock, finished_at or computed_at)

    lifecycle_rows: dict[str, list[dict]] = {}
    if cost_rows is not None:
        lifecycle_rows["lifecycle"] = cost_rows
        lifecycle_rows["tire"] = list(tire_rows or [])

    # Pre-populate the snapshot for the CPM window.
    cost_window = index._window_months()
    if snapshot is None:
        snap_rows = cost_window_rows if cost_window_rows is not None else (cost_rows or [])
        snapshot = _snapshot_from_rows(snap_rows, computed_at, cost_window)
    put_snapshot(s3, snapshot, cost_window)

    import boto3 as _boto3
    from services.fleet_intelligence import cost_views as _cost_views

    with ExitStack() as stack:
        stack.enter_context(
            patch.object(index, "_read_portal_rows", lambda **_kw: (lifecycle_rows, read_failure))
        )
        stack.enter_context(patch.object(lifecycle_cache, "_client", lambda _c: s3))
        stack.enter_context(patch.object(lifecycle_cache, "utcnow", _utcnow))
        stack.enter_context(patch.object(_cost_views, "_utcnow", _utcnow))
        stack.enter_context(
            patch.object(_boto3, "resource", lambda *_a, **_k: ddb or FakeVehiclesDDB(vehicles))
        )
        return index._rebuild_views(deadline=None, clock=None)


def lifecycle_view_from_rows(
    cost_rows: list[dict],
    vehicles_by_id: dict[str, dict] | None = None,
    tire_rows: list[dict] | None = None,
    computed_at: str = "2026-10-06T12:00:00+00:00",
) -> tuple[list[dict], list[dict], str]:
    """What ``index._lifecycle_view`` returns for a scope holding ``cost_rows``."""
    tire_by_vid = {r["vehicleId"]: r for r in (tire_rows or []) if r.get("vehicleId")}
    facts = lifecycle.lifecycle_facts(cost_rows, vehicles_by_id or {}, tire_by_vid)
    return facts, lifecycle.fleet_monthly_trend(cost_rows), computed_at
