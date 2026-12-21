"""
Fleet Intelligence API — Lambda router.

Spec: .kiro/specs/2026-09-02-cms-fleet-intelligence-v1/spec.md § D2, § D3, § D6, § D1
Tier: Tier-1 rendering surface. Deterministic arithmetic only — no LLM SDK in any path.
The reasoning lives in cpm.py / lifecycle.py / pm.py; this module only reads DynamoDB,
dispatches, and shapes the HTTP response. It is deliberately free of any LLM SDK.

Routes (§ D2), all under /api/v1/fleet-intelligence, all Cognito-authorized at the gateway:
    GET  /cpm?groupBy=oem|model|fleet|vehicle
    GET  /cpm/outliers
    GET  /lifecycle                      # fleet-scoped summary (spec 2026-09-14)
    GET  /lifecycle/{vehicleId}
    GET  /pm/schedules
    GET  /pm/compliance
    POST /pm/schedules
    POST /pm/schedules/{id}/complete

Every response body carries `provenance` (§ D1), computed by the deterministic modules
via weakest-input inheritance.

Packaging note: intra-package imports are dual-mode (repo-root for tests, flat inside the
Lambda asset), matching the fallback in cpm/lifecycle/pm and the repo's flat-Lambda
convention (see services/websocket/lambda).
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import threading
import traceback
import datetime
from datetime import date as _date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

_LOG = logging.getLogger(__name__)
if not _LOG.handlers:  # Lambda's root handler is already configured; don't double-emit.
    _LOG.setLevel(logging.INFO)

try:  # repo-root import (tests); flat import inside the Lambda asset
    from services.fleet_intelligence import _auth, adp_rollup, adp_source, campaign_coverage, cost_views, cpm, groundings, health_refresh, health_source, internal_diagnostic_reads, internal_groundings, lifecycle, lifecycle_cache, maker, moves, override_bookings, pm, pm_plans, population_refresh, rebalance_refresh, rebalance_source, recall_source, sim_operator, vehicle_record
    from services.fleet_intelligence.provenance import weakest_provenance
except ModuleNotFoundError:  # pragma: no cover - Lambda runtime path
    import _auth  # type: ignore
    import adp_rollup  # type: ignore
    import adp_source  # type: ignore
    import campaign_coverage  # type: ignore
    import cost_views  # type: ignore
    import cpm  # type: ignore
    import groundings  # type: ignore
    import internal_diagnostic_reads  # type: ignore
    import internal_groundings  # type: ignore
    import lifecycle  # type: ignore
    import lifecycle_cache  # type: ignore
    import maker  # type: ignore
    import moves  # type: ignore
    import pm  # type: ignore
    import pm_plans  # type: ignore
    import population_refresh  # type: ignore
    import rebalance_refresh  # type: ignore
    import rebalance_source  # type: ignore
    import recall_source  # type: ignore
    import override_bookings  # type: ignore
    import sim_operator  # type: ignore
    import health_refresh  # type: ignore
    import health_source  # type: ignore
    import vehicle_record  # type: ignore
    from provenance import weakest_provenance  # type: ignore

# Upper bound on the lifecycle projection horizon. analyze_sell_timing walks one
# month per iteration, so an unbounded caller-supplied value is a cheap way to
# burn Lambda time. 600 months is 50 years — far past any vehicle's life. The
# precomputed lifecycle facts carry the crossover at exactly this horizon.
_MAX_HORIZON_MONTHS = lifecycle.MAX_HORIZON_MONTHS

_VEHICLES_TABLE = os.environ.get("VEHICLES_TABLE_NAME", "")
_COST_ACTIONS_TABLE = os.environ.get("COST_ACTIONS_TABLE_NAME", "")
_GROUNDINGS_TABLE = os.environ.get("GROUNDINGS_TABLE_NAME", "")
_FLEET_LOCATIONS_TABLE = os.environ.get("FLEET_LOCATIONS_TABLE_NAME", "")
# CMS fleets table: GetItem of a fleet's ``fleetType`` decides whether rebalancing applies
# (issue 2026-10-21-fi-rebalance-fleets-by-type).
_FLEETS_TABLE = os.environ.get("FLEETS_TABLE_NAME", "")
_VEHICLE_MOVES_TABLE = os.environ.get("VEHICLE_MOVES_TABLE_NAME", "")
_AVX_ACTIONS_TABLE = os.environ.get("AVX_ACTIONS_TABLE_NAME", "")

_CORS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
}

# --------------------------------------------------------------------------- #
# boto3 is imported lazily so module import needs no AWS creds and the
# deterministic-seam test can import this handler without side effects.
# --------------------------------------------------------------------------- #
def _table(name: str):
    import boto3  # local import — never at module load

    return boto3.resource("dynamodb").Table(name)


def _auto_approval_bounds() -> dict:
    """AVX's auto-approval bounds from SSM, read per request (stage E Group 8, G8-D5).

    Raises ``moves.BoundsUnavailable`` on any read or parse failure; the internal move
    route then refuses the move.
    """
    import boto3  # local import — never at module load

    try:
        ssm = boto3.client("ssm")
    except Exception as exc:  # noqa: BLE001 — no client, no bounds: refuse the move
        raise moves.BoundsUnavailable("no SSM client") from exc
    return moves.load_auto_approval_bounds(
        ssm, os.environ.get("AVX_AUTO_APPROVAL_BOUNDS_PARAM", "")
    )


# --------------------------------------------------------------------------- #
# Monotonic clock seam — injectable for tests, never patched on request paths.
# --------------------------------------------------------------------------- #
def _monotonic() -> float:
    """Return a monotonic clock value in seconds. Tests replace this."""
    import time as _time  # noqa: PLC0415
    return _time.monotonic()


def _to_native(obj: Any) -> Any:
    """Convert DynamoDB Decimals to float/int for JSON serialisation."""
    if isinstance(obj, list):
        return [_to_native(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _to_native(v) for k, v in obj.items()}
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    return obj


def _to_ddb(obj: Any) -> Any:
    """Convert Python floats to Decimal for DynamoDB writes — the inverse of _to_native.

    boto3's DynamoDB resource rejects ``float`` outright with
    ``TypeError: Float types are not supported. Use Decimal types instead.``
    Every write into a table must therefore pass through here, and every read
    back out through ``_to_native``.

    Floats are routed via ``str`` so the Decimal carries the float's shortest
    repr rather than its full binary expansion — ``Decimal(str(0.1))`` is
    ``Decimal('0.1')`` where ``Decimal(0.1)`` would be
    ``Decimal('0.1000000000000000055511151231257827')``.

    Note ``bool`` is a subclass of ``int``, not of ``float``, so booleans pass
    through untouched and stay BOOL in DynamoDB.

    Regression guard for issue
    2026-09-12-pm-schedule-create-500-float-to-dynamodb: `create_pm_schedule`
    returns a float `nextDueValue` for the mileage and engine_hours bases, which
    made `POST /pm/schedules` return 500 for every valid body while both read
    routes returned 200.
    """
    if isinstance(obj, list):
        return [_to_ddb(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _to_ddb(v) for k, v in obj.items()}
    if isinstance(obj, float):
        return Decimal(str(obj))
    return obj


def _ok(body: dict[str, Any]) -> dict[str, Any]:
    return {"statusCode": 200, "headers": _CORS, "body": json.dumps(_to_native(body))}


def _err(status: int, message: str) -> dict[str, Any]:
    return {"statusCode": status, "headers": _CORS, "body": json.dumps({"error": message})}


# --------------------------------------------------------------------------- #
# Data access (demo-fleet scale per § D2: read the set once, group in handler)
# --------------------------------------------------------------------------- #
def _window_months() -> int:
    """The ADP cost window in months, from ``FI_WINDOW_MONTHS``. No default."""
    raw = os.environ.get("FI_WINDOW_MONTHS")
    if raw is None:
        raise ValueError(
            "FI_WINDOW_MONTHS environment variable is not set. "
            "There is no default — set it explicitly (e.g. FI_WINDOW_MONTHS=12)."
        )
    try:
        return int(raw)
    except ValueError:
        raise ValueError(
            f"FI_WINDOW_MONTHS={raw!r} is not a valid integer."
        )


def _scan_cost_rows(
    *, fleet_id: str | None = None, poll_interval: float | None = None,
    window_months: int | None = None,
    athena_client: Any = None,
    ddb_client: Any = None,
    deadline: float | None = None,
    clock: Any = None,
    max_polls: int | None = None,
    chunk_workers: int | None = None,
    query_slots: Any = None,
) -> list[dict[str, Any]]:
    """Read the ADP cost rows for the configured window, optionally fleet-scoped.

    ``fleet_id`` is a **fleetId** (e.g. ``flt-meridian-range-001``), already
    normalised by ``_fleet_scope`` — never a vin, never a vehicleId, and never
    the UI's "all fleets" sentinel.  ``None`` is the portal-wide read.

    ``poll_interval`` is forwarded only when set, so request-path callers keep
    adp_source's default poll budget; the scheduled cache refresh passes a longer
    interval to wait out Athena queue delay.

    ``window_months`` overrides ``FI_WINDOW_MONTHS`` when provided.  Used by
    ``_read_portal_rows`` to read the lifecycle window without
    re-defining this helper.

    ``athena_client`` / ``ddb_client``: pre-built boto3 clients.  When provided
    they are forwarded to ``adp_source.fetch_cost_rows`` so each ThreadPoolExecutor
    worker can supply its own per-thread Session-derived clients (W3 fix).

    Only the scheduled refresh calls this; no request reads Athena.
    """
    effective_window = window_months if window_months is not None else _window_months()
    extra: dict[str, Any] = {}
    if poll_interval is not None:
        extra["poll_interval"] = poll_interval
    if athena_client is not None:
        extra["athena_client"] = athena_client
    if ddb_client is not None:
        extra["ddb_client"] = ddb_client
    if deadline is not None:
        extra["deadline"] = deadline
        if clock is not None:
            extra["clock"] = clock
    if max_polls is not None:
        extra["max_polls"] = max_polls
    if chunk_workers is not None:
        extra["chunk_workers"] = chunk_workers
    if query_slots is not None:
        extra["query_slots"] = query_slots
    return adp_source.fetch_cost_rows(
        vehicle_ids=None, window_months=effective_window, fleet_id=fleet_id, **extra
    )


# The sentinel the frontend fleet selector sends for "All my fleets"
# (components/fleet-picker/useFleetSelection.ts: ALL_FLEETS_ID = '__all__').
# It is normalised to None — an unfiltered read — at this boundary and nowhere
# deeper, so adp_source has exactly one no-filter branch (None) and never has
# to know about a UI sentinel.  Without this the value would be treated as a
# fleetId, match nothing, and render an empty Cost page that looks like a data
# problem rather than a wiring one.
_ALL_FLEETS_SENTINEL = "__all__"


def _fleet_scope(qs: dict[str, str]) -> str | None:
    """Extract the ADP fleet scope from query params, or None for portal-wide.

    Returns None for an absent param, the "all fleets" sentinel, or a blank/
    whitespace-only value.  Anything else is passed through as a fleetId and,
    if unrecognised, correctly yields an empty result rather than a wide one.
    """
    raw = qs.get("fleetId")
    if raw is None:
        return None
    scope = raw.strip()
    if not scope or scope == _ALL_FLEETS_SENTINEL:
        return None
    return scope


def _lifecycle_window_months() -> int:
    """The ADP lifecycle window in months, from ``FI_LIFECYCLE_WINDOW_MONTHS``.

    Spec D4: this env var is separate from ``FI_WINDOW_MONTHS`` (CPM).
    """
    raw = os.environ.get("FI_LIFECYCLE_WINDOW_MONTHS")
    if raw is None or not raw.strip():
        # Spec D4: the window is configuration with a default of 36.
        return 36
    try:
        return int(raw)
    except ValueError:
        raise ValueError(
            f"FI_LIFECYCLE_WINDOW_MONTHS={raw!r} is not a valid integer."
        )



def _echo_time(value: Any) -> str | None:
    """``value`` re-serialised if it is an ISO 8601 date-time, else None.

    ``lastComputedAt`` repeats the artifact's ``computedAt`` even when the
    artifact is refused, so only a real timestamp may pass: never an arbitrary
    (possibly huge, possibly VIN-shaped) string from a bad artifact.
    """
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        return datetime.datetime.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _load_population() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Read the ADP rollup once and return ``(population, populationUnavailable)``.

    Exactly one of the two is None. Never raises and never computes anything:
    the population is only ever read from the artifact the hourly
    ``refresh-adp-rollup`` task writes (``adp_rollup.py``, unchanged). Freshness
    uses the rollup's own rules (``ADP_ROLLUP_MAX_AGE_SECONDS``, the future-skew
    allowance and ``_parse_computed_at``), so this read and
    ``adp_rollup.load_adp_rollup`` agree on what is fresh.

    Reasons, so the UI never states a wrong one:
      not_computed      no location configured, or the object does not exist
      read_failed       the read failed for another reason (access, throttling)
      stale             older than 26 hours; lastComputedAt is its computedAt
      unexpected_shape  not a JSON object, an unusable computedAt (missing,
                        no UTC offset, future-dated), or refused by
                        _build_population_block
    """
    def unavailable(reason: str, at: Any = None) -> tuple[None, dict[str, Any]]:
        return None, {"reason": reason, "lastComputedAt": _echo_time(at)}

    loc = adp_rollup._rollup_location()
    if loc is None:
        return unavailable("not_computed")
    bucket, key = loc
    try:
        raw = lifecycle_cache._client(None).get_object(Bucket=bucket, Key=key)["Body"].read()
    except Exception as exc:  # noqa: BLE001
        code = ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code")
        if code in ("NoSuchKey", "404", "NotFound") or type(exc).__name__ == "NoSuchKey":
            return unavailable("not_computed")
        safe_code = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9.]{1,64}", code) else "-"
        _LOG.error("population read failed: %s %s", type(exc).__name__, safe_code)
        return unavailable("read_failed")
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return unavailable("unexpected_shape")
    if not isinstance(payload, dict):
        return unavailable("unexpected_shape")
    raw_at = payload.get("computedAt")
    computed_at = adp_rollup._parse_computed_at(raw_at)
    if computed_at is None:
        return unavailable("unexpected_shape", raw_at)
    age = (adp_rollup.utcnow() - computed_at).total_seconds()
    if age < -adp_rollup._MAX_FUTURE_SKEW_SECONDS:
        return unavailable("unexpected_shape", raw_at)
    if age >= adp_rollup.ADP_ROLLUP_MAX_AGE_SECONDS:
        return unavailable("stale", raw_at)
    block = _build_population_block(payload)
    if block is None:
        # Log no artifact content: the refused block is exactly what must not leak.
        _LOG.error("population block refused: unexpected rollup artifact shape")
        return unavailable("unexpected_shape", raw_at)
    return block, None


# --------------------------------------------------------------------------- #
# Route handlers
# --------------------------------------------------------------------------- #
def _handle_cpm(qs: dict[str, str]) -> dict[str, Any]:
    group_by = qs.get("groupBy", "vehicle")
    try:
        cpm.validate_group_by(group_by)
    except cpm.InvalidGroupByError as exc:
        # FIX-GROUP-1 (W2): only the caller-input error becomes a 400.
        # Any other ValueError falls through to the outer 500 handler, which
        # returns type(exc).__name__ only — matches the discipline every
        # other route in this file uses.
        return _err(400, str(exc))
    results, computed_at = _cpm_view(_fleet_scope(qs))
    if group_by not in results:
        # A view published before this grouping existed (groupBy=model,
        # issues/2026-10-28-cpm-by-oem-shows-one-bar/): not computed yet, and the
        # next refresh writes it. The other groupings in the same view still answer.
        raise lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_NOT_COMPUTED, computed_at)
    result = _cpm_result(results, group_by)
    result["computedAt"] = computed_at
    return _ok(result)


def _handle_cpm_outliers(qs: dict[str, str]) -> dict[str, Any]:
    """GET /cpm/outliers — vehicles the ADP snapshot marks as outliers for the scope.

    G6-D2: the route reads the CPM view, which is built from the once-a-day
    snapshot by the scheduled refresh.  No Athena call happens here.
    computedAt is the snapshot's readAt (when the numbers left ADP).

    If the CPM view was built from a snapshot that had no monthly rows for
    dataMonth, the "outliers" key is None and the route answers 503
    not_computed rather than empty data.
    """
    fleet_id = _fleet_scope(qs)
    results, computed_at = _cpm_view(fleet_id)
    outlier_result = results.get("outliers")
    if outlier_result is None:
        raise lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_NOT_COMPUTED, computed_at)
    result = dict(outlier_result)
    result["computedAt"] = computed_at
    return _ok(result)


def _handle_cost(qs: dict[str, str]) -> dict[str, Any]:
    """GET /cost — fleet cost summary, breakdown and trend from the CPM snapshot.

    G6-D4: summary/breakdown are for the scope's latest month at or before
    dataMonth; null for an empty scope (never $0).  trend is ascending.
    computedAt is the snapshot's readAt.
    """
    fleet_id = _fleet_scope(qs)
    results, computed_at = _cpm_view(fleet_id)
    cost_result = results.get("cost_summary")
    if cost_result is None:
        # No monthly data for this scope: return null fields rather than error.
        body: dict[str, Any] = {
            "dataMonth": None,
            "summary": None,
            "breakdown": None,
            "trend": [],
            "computedAt": computed_at,
            "provenance": "unknown",
        }
        return _ok(body)
    result = dict(cost_result)
    result["computedAt"] = computed_at
    return _ok(result)


def _handle_energy(qs: dict[str, str]) -> dict[str, Any]:
    """GET /energy — the scope's energy use and cost for its latest data month.

    Spec 2026-10-27-fi-energy-tab D4.  Read from the published CPM view (built
    from the daily cost snapshot), never Athena.  Fleet scope is enforced by
    ``_authorize_or_403`` (generic read rule) before this runs, and the view
    loaded is the requested scope's own.  503 ``not_computed`` when the view
    predates the energy rows, ``read_failed`` when the snapshot's energy read
    failed.
    """
    fleet_id = _fleet_scope(qs)
    results, computed_at = _cpm_view(fleet_id)
    energy = results.get("energy")
    if energy is None:
        # A view published before the energy rows existed has neither key.
        reason = results.get("energyUnavailable")
        if reason not in (lifecycle_cache.REASON_NOT_COMPUTED, lifecycle_cache.REASON_READ_FAILED):
            reason = lifecycle_cache.REASON_NOT_COMPUTED
        raise lifecycle_cache.ViewUnavailable(reason, computed_at)
    if not (
        isinstance(energy, dict)
        and isinstance(energy.get("vehicles"), list)
        and isinstance(energy.get("fleets"), list)
        and (energy.get("summary") is None or isinstance(energy.get("summary"), dict))
    ):
        raise lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_UNEXPECTED_SHAPE, computed_at)
    body = dict(energy)
    body["computedAt"] = computed_at
    return _ok(body)


def _handle_lifecycle(vehicle_id: str, qs: dict[str, str]) -> dict[str, Any]:
    fleet_id = _fleet_scope(qs)
    # Validate `horizonMonths` first — before any cache/Athena read — so that
    # bad caller input returns 400 rather than 500 (security review S-SEC-3).
    # Bounded as well as parsed: a huge horizon makes analyze_sell_timing walk
    # that many months, so an unbounded value is a cheap way to burn Lambda time.
    raw_horizon = qs.get("horizonMonths", "36")
    try:
        horizon = int(raw_horizon)
    except (TypeError, ValueError):
        return _err(400, "horizonMonths must be an integer number of months")
    if not 1 <= horizon <= _MAX_HORIZON_MONTHS:
        return _err(
            400, f"horizonMonths must be between 1 and {_MAX_HORIZON_MONTHS}"
        )
    # Read the lifecycle window (FI_LIFECYCLE_WINDOW_MONTHS), matching the landing
    # page. decisions.md "lifecycle/{vehicleId} reads the lifecycle window": both
    # views must agree on the cost history window. The purchase price and
    # provenance come from the same series view, so the same generation as the
    # landing page's row (issue 2026-10-06-fi-vehicle-lifecycle-price-disagrees):
    # every input is as of `computedAt`, and no DynamoDB read happens here.
    rows, vehicle_meta, computed_at = _vehicle_series(vehicle_id, fleet_id)
    if not rows:
        return _err(404, f"No cost history for vehicle {vehicle_id!r}")
    series = sorted(
        (
            {
                "yearMonth": r["yearMonth"],
                "maintenanceCost": float(r.get("maintenanceCost", 0.0)),
                "provenance": r.get("provenance", "simulated"),
            }
            for r in rows
        ),
        key=lambda r: r["yearMonth"],
    )
    # Same defaults as when this read the vehicles table directly, and as the
    # landing page's facts (lifecycle.vehicle_lifecycle_facts).
    vehicle_params = {
        "vehicleId": vehicle_id,
        "purchasePrice": float(vehicle_meta.get("purchasePrice", 60000.0)),
        "provenance": vehicle_meta.get("provenance", "simulated"),
    }
    result = lifecycle.analyze_sell_timing(vehicle_params, series, horizon)
    result["computedAt"] = computed_at
    return _ok(result)


# --------------------------------------------------------------------------- #
# Population block (ADP rollup → Lifecycle response, ADP spec
# 2026-09-30-cms-adp-convergence-stage1 § D10 and decisions.md "2.14 response
# contract"). Totals and averages only, the same shape for every caller.
# --------------------------------------------------------------------------- #

# Field-by-field allowlist with a type per field. Only these fields are copied;
# anything else in the artifact (topCrossovers, evidence, scope, or a key a
# future rollup adds) never reaches the response. Types:
#   "str"  a string           "int"  an integer (not a bool)
#   "num"  a finite number    "int?" / "num?"  the same, or null
# The UI formats every one of these, so a wrong type here would throw while
# rendering and blank the page; the block is refused instead.
_POPULATION_TOP_FIELDS: dict[str, str] = {
    "computedAt": "str", "windowMonths": "int", "horizonMonths": "int", "provenance": "str",
}
_POPULATION_OBJECT_FIELDS: dict[str, dict[str, str]] = {
    "assumptions": {"purchasePriceUsd": "num", "straightLineLifeMonths": "num"},
    "summary": {
        "totalVehicles": "int", "sellRecommendedCount": "int", "sellSoonCount": "int",
        "healthyCount": "int", "insufficientDataCount": "int", "avgMonthsToCrossover": "num?",
    },
}
_POPULATION_LIST_FIELDS: dict[str, dict[str, str]] = {
    "monthlyTrend": {"yearMonth": "str", "avgMaintenance": "num", "vehicleCount": "int"},
    "cohorts": {
        "model": "str", "modelYear": "int?", "vehicles": "int", "sellRecommendedCount": "int",
        "sellSoonCount": "int", "healthyCount": "int", "insufficientDataCount": "int",
        "avgMonthlyMaintenance": "num", "avgCostPerMile": "num?",
    },
}

# Keys that identify one vehicle, its fleet, owner or driver, or a person or
# device (PRD Must Have 7's categories). The final check refuses the block if any
# appears at any depth. Keys are compared case-insensitively with underscores
# and hyphens removed, so vehicle_id, vehicleId and Vehicle-Id are one key.
# Exact names for short tokens that occur inside harmless words ("vin" is in
# "driving"); substrings for the rest, so driverEmail and ownerPhone are caught.
_PER_VEHICLE_KEYS: frozenset[str] = frozenset({
    "vin", "vins", "name", "sub",
})
_PER_VEHICLE_KEY_PARTS: tuple[str, ...] = (
    "vehicleid", "fleetid", "owner", "driver", "email", "phone", "thing", "device",
    "customer", "address", "plate", "userid", "username", "cognito",
    # Substrings, so a future rollup's monthlySeries or topCrossoversByModel is
    # caught too (security review cycle 1 S2).
    "series", "crossovers",
)

# Largest magnitude a browser holds exactly (Number.MAX_SAFE_INTEGER + 1). Anything
# bigger is not a real count or average, and can't be shown faithfully.
_MAX_ABS_NUMBER = 2 ** 53

# A VIN anywhere in a string value (ISO 3779: 17 chars, no I, O or Q), as a
# whole token: not part of a longer run of letters and digits.
_VIN_VALUE = re.compile(r"(?<![A-Z0-9])[A-HJ-NPR-Z0-9]{17}(?![A-Z0-9])")

# Longest string the population may carry. The real fields are short
# (computedAt, provenance, yearMonth, model); a longer one is not data.
_MAX_STRING_LENGTH = 128


def _type_ok(value: Any, kind: str) -> bool:
    if kind.endswith("?"):
        if value is None:
            return True
        kind = kind[:-1]
    if kind == "str":
        return isinstance(value, str) and len(value) <= _MAX_STRING_LENGTH
    if isinstance(value, bool):
        return False
    if kind == "int":
        return isinstance(value, int) and abs(value) <= _MAX_ABS_NUMBER
    if kind == "num":
        # Check ints without float conversion: math.isfinite overflows on a huge int.
        if isinstance(value, int):
            return abs(value) <= _MAX_ABS_NUMBER
        return isinstance(value, float) and math.isfinite(value) and abs(value) <= _MAX_ABS_NUMBER
    return False


def _typed_fields(src: Any, fields: dict[str, str]) -> dict[str, Any] | None:
    """Copy ``fields`` from ``src``; None unless every field is present with its type."""
    if not isinstance(src, dict):
        return None
    out: dict[str, Any] = {}
    for name, kind in fields.items():
        if name not in src or not _type_ok(src[name], kind):
            return None
        out[name] = src[name]
    return out


def _is_per_vehicle_key(key: Any) -> bool:
    k = str(key).replace("_", "").replace("-", "").lower()
    return k in _PER_VEHICLE_KEYS or any(part in k for part in _PER_VEHICLE_KEY_PARTS)


def _has_per_vehicle_data(obj: Any) -> bool:
    """True if a per-vehicle key, or a VIN in a string value, appears at any depth."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if _is_per_vehicle_key(key) or _has_per_vehicle_data(value):
                return True
    elif isinstance(obj, list):
        return any(_has_per_vehicle_data(v) for v in obj)
    elif isinstance(obj, str):
        return _VIN_VALUE.search(obj.upper()) is not None
    return False


def _build_population_block(artifact: Any) -> dict[str, Any] | None:
    """Build the population block from the ADP rollup artifact, or None if refused.

    Every field is copied by name (the allowlists above) and must have its
    type, so a list or object nested where a number belongs cannot carry
    per-vehicle data through, and a null or string where the UI expects a
    number cannot break the page. Returns None, never raises, when the
    artifact's shape is unexpected or the final check finds a per-vehicle key
    or a VIN-shaped value; the caller then reports the population as
    unavailable and still returns the fleet half.
    """
    top = _typed_fields(artifact, _POPULATION_TOP_FIELDS)
    if top is None:
        return None
    block: dict[str, Any] = dict(top)
    for section, fields in _POPULATION_OBJECT_FIELDS.items():
        copied = _typed_fields(artifact.get(section), fields)
        if copied is None:
            return None
        block[section] = copied
    for section, fields in _POPULATION_LIST_FIELDS.items():
        items = artifact.get(section)
        if not isinstance(items, list):
            return None
        copied_items = []
        for item in items:
            copied = _typed_fields(item, fields)
            if copied is None:
                return None
            copied_items.append(copied)
        block[section] = copied_items
    if _has_per_vehicle_data(block):
        return None
    return block


def _handle_fleet_lifecycle(qs: dict[str, str]) -> dict[str, Any]:
    """Fleet-scoped lifecycle summary with ADP population context.

    Route: GET /api/v1/fleet-intelligence/lifecycle  (no vehicleId path param).
    Spec: .kiro/specs/2026-09-14-cms-fleet-lifecycle-view/spec.md § D1, D3.
    ADP convergence: .kiro/specs/2026-09-30-cms-adp-convergence-stage1 § D10.

    Returns the unified response (spec § D10 response contract):
    - Fleet block (top-level keys, unchanged): summary, fleetMonthlyTrend, rows,
      provenance, computedAt.
    - Population block (population key): totals/averages from the 26-hour ADP
      rollup cache, built field by field by _build_population_block. Never a
      per-vehicle list, and the same shape for every caller.
    - populationUnavailable (present only when population is null):
      {reason: "not_computed" | "stale" | "read_failed" | "unexpected_shape",
      lastComputedAt}; see _load_population. One S3 read of the rollup per call.

    Two reads: the scope's precomputed lifecycle view (``_lifecycle_view``:
    per-vehicle facts and the monthly trend, built by the scheduled refresh from
    the cost and tire-health rows and the vehicles table), then the rollup.
    ``lifecycle.summarize_fleet_lifecycle`` turns the facts into the fleet block
    for the requested horizon. No Athena read and no per-vehicle analysis happen
    here (issues 2026-09-25-fleet-lifecycle-athena-queue-delay-504 and
    2026-10-06-fi-lifecycle-cache-fleet-scale); a missing or stale view is a 503.

    The response carries ``computedAt``, when the Athena inputs were read.

    horizonMonths validation mirrors _handle_lifecycle: non-integer → 400,
    out-of-range → 400.  Caller errors surface as 400; everything else falls
    through to the outer 500 handler.
    """
    fleet_id = _fleet_scope(qs)

    raw_horizon = qs.get("horizonMonths", "36")
    try:
        horizon = int(raw_horizon)
    except (TypeError, ValueError):
        return _err(400, "horizonMonths must be an integer number of months")
    if not 1 <= horizon <= _MAX_HORIZON_MONTHS:
        return _err(
            400, f"horizonMonths must be between 1 and {_MAX_HORIZON_MONTHS}"
        )

    facts, monthly_trend, computed_at = _lifecycle_view(fleet_id)
    result = lifecycle.summarize_fleet_lifecycle(facts, monthly_trend, horizon)
    # Staleness is surfaced, not hidden: the inputs may be up to
    # lifecycle_cache.MAX_AGE_SECONDS old.
    result["computedAt"] = computed_at

    # Population block: add ADP-wide aggregates from the precomputed rollup cache.
    # The fleet block (summary, fleetMonthlyTrend, rows, provenance, computedAt)
    # stays at the top level, unchanged. `population` is added next to those keys.
    # Per spec § D10: no per-vehicle keys in the population block, for any caller.
    # A population problem never fails the fleet half: the block is null with a reason.
    population, unavailable = _load_population()
    result["population"] = population
    if unavailable is not None:
        result["populationUnavailable"] = unavailable

    return _ok(result)


# The scheduled refresh (EventBridge → this Lambda) carries this top-level key.
# An API Gateway proxy event cannot: a caller controls only the body, headers,
# path and query string, all of which sit under their own keys.
_REFRESH_TASK_KEY = "fleetIntelligenceTask"
_REFRESH_TASK = "refresh-lifecycle-cache"
# ADP-wide lifecycle rollup refresh (spec 2026-09-25-cms-fi-adp-wide-lifecycle § D3)
_REFRESH_ADP_TASK = "refresh-adp-rollup"
# Recall and warranty cache refresh (G6-1 / G6-11)
_REFRESH_RECALL_TASK = "refresh-recall-cache"
# Spec 2026-10-05-fi-fleet-health-stage-d D4 (task 7.1): hourly fleet-health views.
_REFRESH_HEALTH_TASK = "refresh-health-cache"
# Spec 2026-10-05-fi-fleet-health-stage-d G8-D6 (task 8.1): hourly population caches.
_REFRESH_POPULATION_TASK = "refresh-population-cache"
# Spec 2026-10-06-fi-rebalancing-stage-e G7E-D2 (task 7.1): daily rebalance views.
_REFRESH_REBALANCE_TASK = "refresh-rebalance-cache"
# Spec 2026-11-02-fi-ground-book-return D5: simulated fleet operator return-to-service.
_SIM_OPERATOR_RETURN_TASK = "sim-operator-return"

# Seconds between polls of a refresh query. Both refreshes get a wall-clock
# deadline measured from handler entry, so API-call time counts against the
# budget too (adp_rollup._poll_all and adp_source.run_query check it on every
# loop iteration), and both run their queries concurrently: the lifecycle
# refresh reads the lifecycle-window cost rows, the cost-window cost rows and
# the tire rows in one 3-worker pool; the ADP rollup runs its 4 queries at once.
_REFRESH_POLL_INTERVAL = 4.0

# The refresh's own time budget: the Lambda timeout less headroom for building
# and publishing the views (measured ~16 s at 4,250 vehicles) or writing the
# rollup artifact. `_refresh_deadline` is what both refreshes pass down.
_LAMBDA_TIMEOUT_SECONDS = 900
_REFRESH_HEADROOM_SECONDS = 60
_REFRESH_BUDGET_SECONDS = _LAMBDA_TIMEOUT_SECONDS - _REFRESH_HEADROOM_SECONDS

# Refresh reliability (issue 2026-10-06-fi-lifecycle-cache-fleet-scale). At 4,250
# vehicles the lifecycle refresh is 16 Athena queries (5 cost chunks + 2 makes
# per cost window, 2 tire chunks; 9 when the two windows are equal). With each
# query capped at 60 polls (240 s) and a read's chunks run one after another, 4 of
# 12 refreshes between 12:00 and 14:00Z on 2026-10-06 failed with
# AthenaTimeoutError (after 248-605 s) while the 840 s deadline still had room.
# So the refresh runs a read's chunks concurrently and gives each query a poll
# budget derived from `_REFRESH_BUDGET_SECONDS`, so only the deadline ends a
# query. `_REFRESH_QUERY_SLOTS` bounds how many of its queries are in Athena at
# once: enough that no read waits on another's chunk, well under what 3 reads x
# `_REFRESH_CHUNK_WORKERS` would otherwise put in a shared account-level queue.
_REFRESH_CHUNK_WORKERS = 5
_REFRESH_QUERY_SLOTS = 6
_REFRESH_MAX_POLLS = int(_REFRESH_BUDGET_SECONDS / _REFRESH_POLL_INTERVAL) + 1


def _refresh_deadline(start: float) -> float:
    """The monotonic deadline for a refresh that began at ``start``."""
    return start + _REFRESH_BUDGET_SECONDS


def _read_portal_rows(
    *, poll_interval: float | None = None,
    deadline: float | None = None,
    clock: "Callable[[], float] | None" = None,
    max_polls: int | None = None,
    chunk_workers: int | None = None,
    query_slots: int | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], BaseException | None]:
    """Portal-wide Athena reads for the scheduled refresh (lifecycle window only).

    G6-D2: cost-window rows for CPM now come from the once-a-day snapshot;
    this function reads only the lifecycle-window cost rows and the tire-health
    rows.  Returns ``({"lifecycle": rows, "tire": rows}, first_failure)``.

    Thread safety: each worker builds its boto3 clients from its own
    ``boto3.session.Session()``; the default Session is not thread-safe.
    """
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

    lifecycle_window = _lifecycle_window_months()

    def _clients() -> tuple[Any, Any]:
        import boto3  # noqa: PLC0415

        session = boto3.session.Session()
        return (
            session.client("athena", region_name=os.environ.get("ADP_REGION")),
            session.client("dynamodb"),
        )

    common: dict[str, Any] = {}
    if poll_interval is not None:
        common["poll_interval"] = poll_interval
    if deadline is not None:
        common["deadline"] = deadline
        if clock is not None:
            common["clock"] = clock
    if max_polls is not None:
        common["max_polls"] = max_polls
    if chunk_workers is not None:
        common["chunk_workers"] = chunk_workers
    if query_slots is not None:
        # One semaphore for the whole refresh, so the cap is across its reads.
        common["query_slots"] = threading.BoundedSemaphore(query_slots)

    def _cost(window: int) -> list[dict[str, Any]]:
        athena, ddb = _clients()
        return _scan_cost_rows(
            fleet_id=None, window_months=window, athena_client=athena, ddb_client=ddb,
            **common,
        )

    def _tire() -> list[dict[str, Any]]:
        athena, ddb = _clients()
        return adp_source.fetch_tire_health(
            vehicle_ids=None, fleet_id=None, athena_client=athena, ddb_client=ddb, **common,
        )

    results: dict[str, list[dict[str, Any]]] = {}
    failure: BaseException | None = None
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            ("lifecycle", pool.submit(_cost, lifecycle_window)),
            ("tire", pool.submit(_tire)),
        ]
        for name, future in futures:
            try:
                results[name] = future.result()
            except BaseException as exc:  # noqa: BLE001 — returned to the caller
                failure = failure or exc
    return results, failure


# --------------------------------------------------------------------------- #
# Precomputed views (issue 2026-10-06-fi-lifecycle-cache-fleet-scale)
#
# The scheduled refresh builds, for every scope (all fleets, and each fleet), the
# lifecycle facts, the monthly trend and the cost-per-mile results, plus the
# per-vehicle cost series, and publishes them with lifecycle_cache.publish. The
# routes read one view each. See lifecycle_cache's docstring for the layout.
# --------------------------------------------------------------------------- #

# BatchGetItem in the refresh retries UnprocessedKeys (throttling) this many
# times before failing the refresh: a view built with missing vehicle metadata
# would show default purchase prices to every caller until the next refresh.
_BATCH_GET_ATTEMPTS = 6

_CPM_RESULT_KEYS = ("vehicle", "oem", "fleet", "outliers", "cost_summary")


_UNAVAILABLE_MESSAGE = (
    "Fleet Intelligence data is not available yet. It is recomputed every hour."
)
_RETRY_AFTER_SECONDS = 120


def _rows_by_fleet(cost_rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Cost rows per fleet, by exact equality on each row's stamped ``fleetId``.

    The scope rule: a fleet's view holds exactly the rows a request for that
    fleet used to keep (``r.get("fleetId") == fleet_id``). A row without a
    non-empty string ``fleetId`` belongs to no fleet, only to the all-fleets
    scope. Row order is kept.
    """
    by_fleet: dict[str, list[dict[str, Any]]] = {}
    for row in cost_rows:
        fleet_id = row.get("fleetId")
        if isinstance(fleet_id, str) and fleet_id:
            by_fleet.setdefault(fleet_id, []).append(row)
    return by_fleet


def _scopes(cost_rows: list[dict[str, Any]]) -> list[tuple[str | None, list[dict[str, Any]]]]:
    """``(fleetId or None, rows)`` for the all-fleets scope and every fleet."""
    return [(None, cost_rows)] + sorted(_rows_by_fleet(cost_rows).items())


def _vehicle_metadata(vehicle_ids: Any) -> dict[str, dict[str, Any]]:
    """Vehicle rows by vehicleId, via BatchGetItem (100 keys per call)."""
    import time  # noqa: PLC0415

    import boto3  # noqa: PLC0415

    ids = list(dict.fromkeys(vehicle_ids))
    if not ids:
        return {}
    ddb = boto3.resource("dynamodb")
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(ids), 100):
        request: Any = {_VEHICLES_TABLE: {"Keys": [{"vehicleId": v} for v in ids[i:i + 100]]}}
        for attempt in range(_BATCH_GET_ATTEMPTS):
            response = ddb.batch_get_item(RequestItems=request)
            for item in (response.get("Responses") or {}).get(_VEHICLES_TABLE, []):
                native = _to_native(item)
                out[native["vehicleId"]] = native
            unprocessed = response.get("UnprocessedKeys")
            if not isinstance(unprocessed, dict) or not (
                unprocessed.get(_VEHICLES_TABLE) or {}
            ).get("Keys"):
                break
            request = unprocessed
            time.sleep(min(0.1 * 2 ** attempt, 2.0))
        else:
            raise RuntimeError("vehicle metadata read left unprocessed keys")
    return out


def _cpm_results(
    cost_rows: list[dict[str, Any]], scope: str = "-", not_computed: list[str] | None = None,
) -> dict[str, Any]:
    """The cost-per-mile results for one scope's rows.

    G6-D3: outliers come from the snapshot path (_cpm_views_from_snapshot), not
    from 1.5×-fleet-mean arithmetic.  This function sets outliers and
    cost_summary to None; they are overridden when building from a snapshot.

    A grouping that cannot be computed (``group_cpm_by`` refuses a row missing
    its grouping key) is stored as None, so only requests for that grouping fail
    (a 500, as when it was computed per request) instead of the whole refresh.
    """
    def _group(group_by: str) -> dict[str, Any] | None:
        try:
            return cpm.group_cpm_by(cost_rows, group_by=group_by)
        except Exception as exc:  # noqa: BLE001 — any error was a per-request 500 before
            _LOG.error("cpm grouping not computed: scope=%s groupBy=%s %s",
                       scope, group_by, type(exc).__name__)
            if not_computed is not None:
                not_computed.append(f"cpm:{scope}:{group_by}")
            return None

    by_vehicle = _group("vehicle")
    return {
        "vehicle": by_vehicle,
        "oem": _group("oem"),
        "fleet": _group("fleet"),
        "outliers": None,       # snapshot path only
        "cost_summary": None,   # snapshot path only
    }


def _lifecycle_views(
    cost_rows: list[dict[str, Any]], tire_rows: list[dict[str, Any]],
    not_computed: list[str] | None = None,
    vehicles_by_id: dict[str, dict[str, Any]] | None = None,
) -> list[tuple[str, str, dict[str, Any], dict[str, Any]]]:
    """One lifecycle view per scope: per-vehicle facts and the monthly trend.

    Each fact also carries ``scopeFleetId``, the fleetId stamped on that
    vehicle's cost rows (what the scope rule compares), so a reader can check
    every fact in a fleet's view belongs to that fleet.

    A scope whose facts cannot be computed (a vehicle's rows the analysis
    refuses) is published as ``{"notComputed": true}``, so only
    requests for that scope fail (a 500, as when the analysis ran per request)
    while every other scope, and the cost-window views, still publish.

    ``vehicles_by_id`` is the refresh's one metadata read, shared with
    ``_series_views``; read here when not given.
    """
    tire_by_vid = {row["vehicleId"]: row for row in tire_rows if row.get("vehicleId")}
    if vehicles_by_id is None:
        vehicles_by_id = _vehicle_metadata(r["vehicleId"] for r in cost_rows if r.get("vehicleId"))
    views = []
    for fleet_id, rows in _scopes(cost_rows):
        try:
            facts = lifecycle.lifecycle_facts(rows, vehicles_by_id, tire_by_vid)
            stamped: dict[str, Any] = {}
            for row in rows:
                stamped.setdefault(row["vehicleId"], row.get("fleetId"))
            for fact in facts:
                fact["scopeFleetId"] = stamped[fact["vehicleId"]]
            trend = lifecycle.fleet_monthly_trend(rows)
        except Exception as exc:  # noqa: BLE001 — any error was a per-request 500 before
            # Type only: messages can carry row values.
            _LOG.error("lifecycle scope not computed: scope=%s %s",
                       fleet_id or "all", type(exc).__name__)
            if not_computed is not None:
                not_computed.append(f"lifecycle:{fleet_id or 'all'}")
            views.append((
                lifecycle_cache.KIND_LIFECYCLE, lifecycle_cache.scope_name(fleet_id),
                {"fleetId": fleet_id},
                {"notComputed": True, "maxHorizonMonths": lifecycle.MAX_HORIZON_MONTHS},
            ))
            continue
        views.append((
            lifecycle_cache.KIND_LIFECYCLE, lifecycle_cache.scope_name(fleet_id),
            {"fleetId": fleet_id},
            {
                "facts": facts,
                "fleetMonthlyTrend": trend,
                "maxHorizonMonths": lifecycle.MAX_HORIZON_MONTHS,
            },
        ))
    return views


# The vehicle fields the per-vehicle route needs, stored next to its series so
# both come from one generation (issue 2026-10-06-fi-vehicle-lifecycle-price-
# disagrees). Only keys the vehicle row has, so the route's defaults apply
# exactly as they did when it read the vehicles table. An allowlist on purpose:
# the vehicle row can hold owner or driver details, and nothing about a vehicle
# beyond these two fields belongs in a shard that holds 1/16 of all vehicles, so
# never widen this to the whole row (test_each_shard_carries_metadata_for_
# exactly_its_vehicles_and_only_two_fields seeds a PII-shaped field to catch that).
_SERIES_VEHICLE_FIELDS = ("purchasePrice", "provenance")


def _series_views(
    cost_rows: list[dict[str, Any]], vehicles_by_id: dict[str, dict[str, Any]],
) -> list[tuple[str, str, dict[str, Any], dict[str, Any]]]:
    """Per-vehicle cost series for the per-vehicle route, sharded by vehicleId.

    Each shard also carries ``vehicleMeta``: purchase price and provenance for
    every vehicle in it, from ``vehicles_by_id`` (the refresh's metadata read,
    the same one the lifecycle facts use).
    """
    shards: list[dict[str, list[dict[str, Any]]]] = [
        {} for _ in range(lifecycle_cache.SERIES_SHARDS)
    ]
    metas: list[dict[str, dict[str, Any]]] = [
        {} for _ in range(lifecycle_cache.SERIES_SHARDS)
    ]
    for row in cost_rows:
        vehicle_id = row.get("vehicleId")
        if not isinstance(vehicle_id, str) or not vehicle_id:
            continue
        shard = lifecycle_cache.series_shard(vehicle_id)
        shards[shard].setdefault(vehicle_id, []).append({
            "yearMonth": row.get("yearMonth"),
            "maintenanceCost": row.get("maintenanceCost", 0.0),
            "provenance": row.get("provenance", "simulated"),
            "fleetId": row.get("fleetId"),
        })
        if vehicle_id not in metas[shard]:
            vehicle = vehicles_by_id.get(vehicle_id)
            metas[shard][vehicle_id] = (
                {k: vehicle[k] for k in _SERIES_VEHICLE_FIELDS if k in vehicle}
                if isinstance(vehicle, dict) else {}
            )
    return [
        (lifecycle_cache.KIND_SERIES, lifecycle_cache.series_shard_name(i), {"shard": i},
         {"vehicles": shard, "vehicleMeta": metas[i]})
        for i, shard in enumerate(shards)
    ]


def _cpm_views(
    cost_rows: list[dict[str, Any]], not_computed: list[str] | None = None,
) -> list[tuple[str, str, dict[str, Any], dict[str, Any]]]:
    return [
        (lifecycle_cache.KIND_CPM, lifecycle_cache.scope_name(fleet_id), {"fleetId": fleet_id},
         {"results": _cpm_results(rows, fleet_id or "all", not_computed)})
        for fleet_id, rows in _scopes(cost_rows)
    ]


# --------------------------------------------------------------------------- #
# Snapshot-based CPM view building (G6-D2, G6-D3, G6-D4)
# --------------------------------------------------------------------------- #

def _normalize_snapshot_row(r: dict[str, Any]) -> dict[str, Any]:
    """Convert a snake_case snapshot monthly row to the camelCase shape cpm.group_cpm_by expects.

    fuelCost = energy_cost (fleet is all-electric, spec "What exists today").
    leaseCost and insuranceCost are additive; cpm._row_cost sums all four.
    ``model`` is copied only when the row has it: a row read before the field
    existed must not be grouped as a model named "" (the caller checks the
    whole snapshot with ``cost_views.monthly_rows_carry_model``).
    """
    out = {
        "vehicleId": r.get("vehicle_id", ""),
        "fleetId": r.get("fleet_id", ""),
        "yearMonth": r.get("year_month", ""),
        "make": r.get("make", ""),
        "maintenanceCost": float(r.get("maintenance_cost") or 0.0),
        "fuelCost": float(r.get("energy_cost") or 0.0),
        "leaseCost": float(r.get("lease_cost") or 0.0),
        "insuranceCost": float(r.get("insurance_cost") or 0.0),
        "totalMiles": float(r.get("miles") or 0.0),
        "provenance": r.get("provenance", "simulated"),
    }
    if cost_views.MODEL_FIELD in r:
        out["model"] = r[cost_views.MODEL_FIELD]
    return out


def _build_cpm_outlier_result(
    snapshot: dict[str, Any],
    fleet_id: str | None,
    scope_monthly: list[dict[str, Any]],
    scope_outliers: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Build the outlier result for one scope from snapshot data.

    Returns None (not_computed) when the snapshot has no monthly row for
    dataMonth — the ADP monthly job has not run yet (G6-D4).
    """
    data_month = snapshot.get("dataMonth") or ""

    # Check portal-wide monthly coverage for dataMonth.
    all_monthly = snapshot.get("monthly", [])
    if data_month and not any(r.get("year_month") == data_month for r in all_monthly):
        return None  # ADP monthly job hasn't run; outliers not_computed.

    # Build fleetMeanCpm: per-vehicle window CPM (sum cost / sum miles over the
    # window) then unweighted mean over vehicles with window CPM > 0.  G6-D4.
    vehicle_total_cost: dict[str, float] = {}
    vehicle_total_miles: dict[str, float] = {}
    for r in scope_monthly:
        vid = r.get("vehicle_id") or ""
        if not vid:
            continue
        vehicle_total_cost[vid] = vehicle_total_cost.get(vid, 0.0) + (r.get("total_cost") or 0.0)
        vehicle_total_miles[vid] = vehicle_total_miles.get(vid, 0.0) + (r.get("miles") or 0.0)
    per_vehicle_window_cpms = [
        vehicle_total_cost[vid] / vehicle_total_miles[vid]
        for vid in vehicle_total_cost
        if vehicle_total_miles.get(vid, 0.0) > 0
        and vehicle_total_cost[vid] / vehicle_total_miles[vid] > 0
    ]
    fleet_mean_cpm = (
        sum(per_vehicle_window_cpms) / len(per_vehicle_window_cpms)
        if per_vehicle_window_cpms else 0.0
    )

    # Build (vehicle_id, year_month) → (total_cost, miles) join map.
    monthly_join: dict[tuple[str, str], tuple[float, float]] = {}
    all_provenances: list[str] = []
    for r in scope_monthly:
        vid = r.get("vehicle_id") or ""
        ym = r.get("year_month") or ""
        if vid and ym:
            monthly_join[(vid, ym)] = (
                float(r.get("total_cost") or 0.0),
                float(r.get("miles") or 0.0),
            )
        if r.get("provenance"):
            all_provenances.append(str(r["provenance"]))

    # Build data rows from scope's outlier rows.
    data: list[dict[str, Any]] = []
    for r in scope_outliers:
        vid = r.get("vehicle_id") or ""
        ym = r.get("year_month") or ""
        # Joined totalCost/totalMiles from the monthly snapshot (None when the
        # vehicle-month is absent from the monthly rows — G6-D4).
        join = monthly_join.get((vid, ym))
        total_cost = join[0] if join is not None else None
        total_miles = join[1] if join is not None else None
        row_out: dict[str, Any] = {
            "group": vid,
            "cpm": r.get("cost_per_mile"),  # None stays None (G6-D3)
            "totalCost": total_cost,
            "totalMiles": total_miles,
            "ratioCohort": r.get("ratio_cohort"),  # None stays None
            "method": r.get("method") or "",
        }
        for src, dst in [
            ("year_month", "yearMonth"),
            ("fleet_id", "fleetId"),
            ("flag", "flag"),
            ("severity", "severity"),
            ("ratio_own", "ratioOwn"),
            ("own_mean", "ownMeanCpm"),
            ("cohort_median", "cohortMedianCpm"),
            # The ADP view carries a per-metric energy ratio (energy_ratio_cohort)
            # separate from the total-cost ratio_cohort. The UI picks by `flag`
            # (issues/2026-10-09-fi-cost-screen-defects/): a `flag === "energy"`
            # row shown with the total-cost ratio read ×0.92 next to a warning,
            # which contradicted the flag.
            ("energy_ratio_cohort", "ratioCohortEnergy"),
            ("energy_excess_usd", "energyExcessUsd"),
            ("energy_method", "energyMethod"),
        ]:
            if src in r:
                row_out[dst] = r[src]
        data.append(row_out)
        if r.get("provenance"):
            all_provenances.append(str(r["provenance"]))

    provenance = weakest_provenance(all_provenances) if all_provenances else "unknown"
    return {
        "data": data,
        "fleetMeanCpm": fleet_mean_cpm,
        "provenance": provenance,
    }


def _build_cost_summary_result(
    snapshot: dict[str, Any],
    fleet_id: str | None,
    scope_monthly: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Build GET /cost body for one scope from snapshot monthly rows (G6-D4).

    summary/breakdown: for the scope's latest month at or before dataMonth.
    trend: ascending by yearMonth.
    Returns None when scope_monthly is empty.
    """
    if not scope_monthly:
        return None

    data_month = snapshot.get("dataMonth") or ""

    # Determine the effective "latest month" for this scope.
    months = sorted({r.get("year_month", "") for r in scope_monthly if r.get("year_month")})
    if not months:
        return None
    if data_month:
        eligible = [m for m in months if m <= data_month]
        latest_month = eligible[-1] if eligible else months[-1]
    else:
        latest_month = months[-1]

    provenances: list[str] = []

    # Build trend (ascending) — all months for the scope.
    trend_by_month: dict[str, dict[str, Any]] = {}
    for r in scope_monthly:
        ym = r.get("year_month") or ""
        if not ym:
            continue
        entry = trend_by_month.setdefault(ym, {
            "yearMonth": ym, "energy": 0.0, "maintenance": 0.0,
            "lease": 0.0, "insurance": 0.0, "totalCost": 0.0, "vehicleCount": 0,
        })
        entry["energy"] += float(r.get("energy_cost") or 0.0)
        entry["maintenance"] += float(r.get("maintenance_cost") or 0.0)
        entry["lease"] += float(r.get("lease_cost") or 0.0)
        entry["insurance"] += float(r.get("insurance_cost") or 0.0)
        entry["totalCost"] += float(r.get("total_cost") or 0.0)
        entry["vehicleCount"] += 1
        if r.get("provenance"):
            provenances.append(str(r["provenance"]))

    trend = [trend_by_month[m] for m in sorted(trend_by_month)]

    # summary and breakdown for latest_month only.
    latest_rows = [r for r in scope_monthly if r.get("year_month") == latest_month]
    total_cost = sum(float(r.get("total_cost") or 0.0) for r in latest_rows)
    energy = sum(float(r.get("energy_cost") or 0.0) for r in latest_rows)
    maint = sum(float(r.get("maintenance_cost") or 0.0) for r in latest_rows)
    lease = sum(float(r.get("lease_cost") or 0.0) for r in latest_rows)
    insurance = sum(float(r.get("insurance_cost") or 0.0) for r in latest_rows)
    vehicle_count = len({r.get("vehicle_id") for r in latest_rows if r.get("vehicle_id")})

    maint_ratio = maint / total_cost if total_cost > 0 else None
    avg_cost = total_cost / vehicle_count if vehicle_count > 0 else None

    provenance = weakest_provenance(provenances) if provenances else "unknown"

    return {
        "dataMonth": data_month or latest_month,
        "summary": {
            "yearMonth": latest_month,
            "totalCost": total_cost,
            "avgCostPerVehicle": avg_cost,
            "maintenanceRatio": maint_ratio,
            "vehicleCount": vehicle_count,
        } if latest_rows else None,
        "breakdown": {
            "yearMonth": latest_month,
            "energy": energy,
            "maintenance": maint,
            "lease": lease,
            "insurance": insurance,
            "totalCost": total_cost,
        } if latest_rows else None,
        "trend": trend,
        "provenance": provenance,
    }


_ENERGY_SUM_FIELDS: tuple[tuple[str, str], ...] = (
    ("kwh", "kwh"),
    ("depot_kwh", "depotKwh"),
    ("public_kwh", "publicKwh"),
    ("energy_cost", "energyCost"),
    ("depot_cost", "depotCost"),
    ("public_cost", "publicCost"),
)

_ENERGY_OUTLIER_FLAGS = frozenset({"energy", "both"})


def _ratio(numerator: float, denominator: float) -> float | None:
    """numerator / denominator, or None when the denominator is 0."""
    return numerator / denominator if denominator > 0 else None


def _energy_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Summed kWh/USD fields and the derived ratios for a set of energy rows."""
    sums = {dst: 0.0 for _src, dst in _ENERGY_SUM_FIELDS}
    for r in rows:
        for src, dst in _ENERGY_SUM_FIELDS:
            sums[dst] += float(r.get(src) or 0.0)
    return {
        **sums,
        "costPerKwh": _ratio(sums["energyCost"], sums["kwh"]),
        "depotCostPerKwh": _ratio(sums["depotCost"], sums["depotKwh"]),
        "publicCostPerKwh": _ratio(sums["publicCost"], sums["publicKwh"]),
        "depotKwhShare": _ratio(sums["depotKwh"], sums["kwh"]),
    }


def _build_energy_result(
    snapshot: dict[str, Any],
    scope_energy: list[dict[str, Any]],
    scope_outliers: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build the GET /energy body for one scope (spec 2026-10-27-fi-energy-tab D4).

    Month: the scope's latest month at or before ``dataMonth`` (the /cost rule),
    so the Energy tab and the Cost Breakdown show the same month.  ``summary``
    is null and the lists empty for a scope with no energy rows (never zeros).
    A vehicle's ``energyOutlier`` comes from the snapshot's outlier row for the
    same vehicle and month when its flag is ``energy`` or ``both``.
    """
    data_month = snapshot.get("dataMonth") or ""
    months = sorted({r.get("year_month") or "" for r in scope_energy} - {""})
    if not months:
        return {
            "dataMonth": data_month or None,
            "summary": None,
            "fleets": [],
            "vehicles": [],
            "energyOutlierCount": 0,
            "provenance": "unknown",
        }
    eligible = [m for m in months if m <= data_month] if data_month else months
    latest_month = eligible[-1] if eligible else months[-1]
    latest_rows = [r for r in scope_energy if r.get("year_month") == latest_month]

    outlier_by_vehicle: dict[str, dict[str, Any]] = {}
    for o in scope_outliers:
        if o.get("year_month") != latest_month or o.get("flag") not in _ENERGY_OUTLIER_FLAGS:
            continue
        vid = o.get("vehicle_id") or ""
        if vid:
            outlier_by_vehicle[vid] = {
                "flag": o.get("flag"),
                "ratioCohortEnergy": o.get("energy_ratio_cohort"),
                "energyExcessUsd": o.get("energy_excess_usd"),
                "severity": o.get("severity"),
            }

    by_vehicle: dict[str, list[dict[str, Any]]] = {}
    by_fleet: dict[str, list[dict[str, Any]]] = {}
    for r in latest_rows:
        vid = r.get("vehicle_id") or ""
        if not vid:
            continue
        by_vehicle.setdefault(vid, []).append(r)
        by_fleet.setdefault(r.get("fleet_id") or "", []).append(r)

    vehicles: list[dict[str, Any]] = []
    for vid, rows in by_vehicle.items():
        metrics = _energy_metrics(rows)
        vehicles.append({
            "vehicleId": vid,
            "fleetId": rows[0].get("fleet_id") or None,
            **{k: metrics[k] for k in (
                "kwh", "depotKwh", "publicKwh", "energyCost", "depotCost",
                "publicCost", "costPerKwh", "depotKwhShare",
            )},
            "energyOutlier": outlier_by_vehicle.get(vid),
        })
    vehicles.sort(key=lambda v: (-v["energyCost"], v["vehicleId"]))

    fleets = [
        {"fleetId": fid or None, "vehicleCount": len({r.get("vehicle_id") for r in rows}),
         **_energy_metrics(rows)}
        for fid, rows in sorted(by_fleet.items())
    ]

    provenances = [str(r["provenance"]) for r in scope_energy if r.get("provenance")]
    return {
        "dataMonth": data_month or latest_month,
        "summary": {
            "yearMonth": latest_month,
            "vehicleCount": len(by_vehicle),
            **_energy_metrics(latest_rows),
        },
        "fleets": fleets,
        "vehicles": vehicles,
        "energyOutlierCount": sum(1 for v in vehicles if v["energyOutlier"] is not None),
        "provenance": weakest_provenance(provenances) if provenances else "unknown",
    }


def _cpm_views_from_snapshot(
    snapshot: dict[str, Any],
    not_computed: list[str] | None = None,
) -> list[tuple[str, str, dict[str, Any], dict[str, Any]]]:
    """Build CPM views for all scopes from the cost snapshot (G6-D2).

    One manifest entry per scope (all-fleet + each fleet_id that appears in the
    snapshot's monthly rows).  The outliers and cost_summary results come from the
    snapshot; vehicle/oem/fleet from normalised monthly rows via cpm.group_cpm_by.
    """
    monthly_rows = snapshot.get("monthly", [])
    outlier_rows = snapshot.get("outliers", [])
    # Spec 2026-10-27-fi-energy-tab D3/D4: absent key = snapshot written before
    # the energy rows existed (not_computed); null = the energy read failed.
    if cost_views.ENERGY_KEY not in snapshot:
        energy_rows: list[dict[str, Any]] | None = None
        energy_unavailable: str | None = lifecycle_cache.REASON_NOT_COMPUTED
    elif snapshot.get(cost_views.ENERGY_KEY) is None:
        energy_rows = None
        energy_unavailable = lifecycle_cache.REASON_READ_FAILED
    else:
        energy_rows = snapshot[cost_views.ENERGY_KEY]
        energy_unavailable = None
    if energy_unavailable == lifecycle_cache.REASON_READ_FAILED and not_computed is not None:
        # Keeps FiLifecycleScopesNotComputedAlarm raised on every refresh while the
        # snapshot carries energy: null (review cycle 1 W1).
        not_computed.append("energy:snapshot")

    # Build per-fleet dicts.
    by_fleet_monthly: dict[str, list[dict[str, Any]]] = {}
    by_fleet_outliers: dict[str, list[dict[str, Any]]] = {}
    by_fleet_energy: dict[str, list[dict[str, Any]]] = {}
    for r in monthly_rows:
        fid = r.get("fleet_id")
        if fid:
            by_fleet_monthly.setdefault(fid, []).append(r)
    for r in outlier_rows:
        fid = r.get("fleet_id")
        if fid:
            by_fleet_outliers.setdefault(fid, []).append(r)
    for r in energy_rows or []:
        fid = r.get("fleet_id")
        if fid:
            by_fleet_energy.setdefault(fid, []).append(r)

    all_fleet_ids = sorted(by_fleet_monthly)
    scopes = [(None, monthly_rows, outlier_rows, energy_rows or [])] + [
        (fid, by_fleet_monthly[fid], by_fleet_outliers.get(fid, []), by_fleet_energy.get(fid, []))
        for fid in all_fleet_ids
    ]
    # A snapshot read before monthly rows carried model publishes no "model"
    # result at all, so GET /cpm?groupBy=model answers 503 not_computed until the
    # next snapshot (snapshot_needs_refresh asks for it). Waiting is not a failure,
    # so it adds nothing to not_computed (issues/2026-10-28-cpm-by-oem-shows-one-bar/).
    with_model = cost_views.monthly_rows_carry_model(snapshot)

    views = []
    for fleet_id, scope_monthly, scope_outliers, scope_energy in scopes:
        camel_rows = [_normalize_snapshot_row(r) for r in scope_monthly]
        try:
            cpm_r_vehicle = cpm.group_cpm_by(camel_rows, group_by="vehicle")
            cpm_r_oem = cpm.group_cpm_by(camel_rows, group_by="oem")
            cpm_r_fleet = cpm.group_cpm_by(camel_rows, group_by="fleet")
        except Exception as exc:  # noqa: BLE001
            _LOG.error("cpm grouping not computed from snapshot: scope=%s %s",
                       fleet_id or "all", type(exc).__name__)
            if not_computed is not None:
                not_computed.append(f"cpm:{fleet_id or 'all'}:snapshot")
            continue

        outlier_result = _build_cpm_outlier_result(snapshot, fleet_id, scope_monthly, scope_outliers)
        cost_summary_result = _build_cost_summary_result(snapshot, fleet_id, scope_monthly)

        results: dict[str, Any] = {
            "vehicle": cpm_r_vehicle,
            "oem": cpm_r_oem,
            "fleet": cpm_r_fleet,
            "outliers": outlier_result,
            "cost_summary": cost_summary_result,
            "energy": None,
            "energyUnavailable": energy_unavailable,
        }
        if with_model:
            # Its own guard: a model failure is a 500 on groupBy=model only, and
            # every other view of the scope still publishes.
            try:
                results["model"] = cpm.group_cpm_by(camel_rows, group_by="model")
            except Exception as exc:  # noqa: BLE001
                _LOG.error("cpm grouping not computed from snapshot: scope=%s groupBy=model %s",
                           fleet_id or "all", type(exc).__name__)
                results["model"] = None
                if not_computed is not None:
                    not_computed.append(f"cpm:{fleet_id or 'all'}:model")
        if energy_rows is not None:
            try:
                results["energy"] = _build_energy_result(snapshot, scope_energy, scope_outliers)
            except Exception as exc:  # noqa: BLE001 — the cost views must still publish (D3)
                _LOG.error("energy not computed from snapshot: scope=%s %s",
                           fleet_id or "all", type(exc).__name__)
                results["energyUnavailable"] = lifecycle_cache.REASON_NOT_COMPUTED
                if not_computed is not None:
                    not_computed.append(f"energy:{fleet_id or 'all'}:snapshot")
        views.append((
            lifecycle_cache.KIND_CPM,
            lifecycle_cache.scope_name(fleet_id),
            {"fleetId": fleet_id},
            {"results": results, "snapshotReadAt": snapshot.get("readAt", "")},
        ))
    return views


def _refresh_cost_snapshot(
    s3: Any,
    cost_window: int,
    deadline: float | None,
    clock: Any,
) -> dict[str, Any] | None:
    """Read Athena for the CPM snapshot (G6-D2). Writes attempt marker before reading.

    Returns the freshly written snapshot (or None if the write failed).
    Both fetches are called with None as the only positional arg (portal-wide).
    """
    cost_views.write_attempt_marker(s3, cost_window)
    kwargs: dict[str, Any] = {"poll_interval": _REFRESH_POLL_INTERVAL}
    if deadline is not None:
        kwargs["deadline"] = deadline
        if clock is not None:
            kwargs["clock"] = clock
    monthly = adp_source.fetch_vehicle_cost_monthly(
        None, window_months=cost_window, **kwargs
    )
    outliers = adp_source.fetch_vehicle_cost_outliers(None, **kwargs)
    # Spec 2026-10-27-fi-energy-tab D3: the energy read is isolated.  A failure
    # here (e.g. an ADP deployment without vehicle_energy_monthly) writes the
    # snapshot with energy null, so /cost and /cpm keep refreshing and /energy
    # answers read_failed until the next daily snapshot.
    energy: list[dict[str, Any]] | None
    energy_error: str | None = None
    try:
        energy = adp_source.fetch_vehicle_energy_monthly(
            None, window_months=cost_window, **kwargs
        )
    except Exception as exc:  # noqa: BLE001 — recorded, not raised
        _LOG.error("energy not computed: rows not read for the cost snapshot: %s",
                   type(exc).__name__)
        energy = None
        energy_error = type(exc).__name__
    today = adp_source._today()
    data_month = (today.replace(day=1) - datetime.timedelta(days=1)).strftime("%Y-%m")
    read_at = lifecycle_cache.utcnow()
    cost_views.write_snapshot(
        s3, cost_window, read_at, data_month, monthly, outliers,
        energy_rows=energy, energy_error=energy_error,
    )
    return cost_views.read_snapshot(s3, cost_window)


def _rebuild_views(
    *, deadline: float | None, clock: Any, not_computed: list[str] | None = None,
) -> dict[str, Any]:
    """Read the portal-wide rows and publish every view. Raises the first failure.

    G6-D2: the lifecycle manifest holds lifecycle + series kinds (Athena read).
    The CPM views are built from the once-a-day snapshot.

    When cost_window == lifecycle_window, lifecycle+CPM share one manifest so
    lifecycle_cache's single-manifest-per-window constraint is respected.
    When cost_window != lifecycle_window, separate manifests are published.

    Failure handling: when lifecycle fails, the lifecycle manifest is not
    updated.  When the snapshot fails, the CPM manifest is not updated, except
    that a failed refresh asked for only by a newer snapshot format (the
    snapshot read is < 24 h old) keeps publishing from the snapshot read.
    Either failure is independent (for diff windows); for equal windows, a
    lifecycle failure means the combined manifest is not published.

    ``not_computed`` (the caller's list, so it survives a raise) collects every
    scope or grouping the refresh could not compute.
    """
    lifecycle_window = _lifecycle_window_months()
    cost_window = _window_months()
    if not_computed is None:
        not_computed = []
    rows, failure = _read_portal_rows(
        poll_interval=_REFRESH_POLL_INTERVAL,
        deadline=deadline, clock=clock,
        max_polls=_REFRESH_MAX_POLLS, chunk_workers=_REFRESH_CHUNK_WORKERS,
        query_slots=_REFRESH_QUERY_SLOTS,
    )
    failures = [failure] if failure is not None else []

    def _attempt(step: "Callable[[], Any]") -> Any:
        try:
            return step()
        except Exception as exc:  # noqa: BLE001 — raised below
            failures.append(exc)
            return None

    published_windows: list[int] = []
    published_cpm_windows: list[int] = []
    lifecycle_computed = lifecycle_cache.utcnow()

    # Build lifecycle views.
    life_kinds = [lifecycle_cache.KIND_LIFECYCLE, lifecycle_cache.KIND_SERIES]
    life_views = None
    if "lifecycle" in rows and "tire" in rows:
        def _build_lifecycle_window() -> list:
            vehicles_by_id = _vehicle_metadata(
                r["vehicleId"] for r in rows["lifecycle"] if r.get("vehicleId")
            )
            return (
                _lifecycle_views(
                    rows["lifecycle"], rows["tire"], not_computed, vehicles_by_id=vehicles_by_id,
                )
                + _series_views(rows["lifecycle"], vehicles_by_id)
            )
        life_views = _attempt(_build_lifecycle_window)

    # Read or refresh the CPM snapshot.
    s3 = lifecycle_cache._client(None)
    snapshot = _attempt(lambda: cost_views.read_snapshot(s3, cost_window))
    if snapshot is None or cost_views.snapshot_needs_refresh(snapshot):
        marker_age = cost_views.attempt_marker_age_seconds(s3, cost_window)
        if cost_views.attempt_cool_down_expired(marker_age):
            previous = snapshot
            snapshot = _attempt(
                lambda: _refresh_cost_snapshot(s3, cost_window, deadline, clock)
            )
            if (snapshot is None and previous is not None
                    and not cost_views.snapshot_is_due_by_age(previous)):
                # The refresh was asked for only because the snapshot predates a
                # newer format (energy rows, model field), and it produced nothing:
                # keep publishing from the snapshot just read, so the cost routes
                # don't go stale while the new format waits. If the refresh raised,
                # the failure is in `failures`, so the run raises and alarms; the
                # next hourly run retries (issues/2026-10-28-cpm-by-oem-shows-one-bar/
                # review W1).
                snapshot = previous

    # Build CPM views from snapshot.
    cpm_views_list: list | None = None
    cpm_read_at = lifecycle_computed
    cpm_fleets: list[str] = []
    if snapshot is not None and cost_views.snapshot_is_usable(snapshot):
        cpm_views_list = _attempt(lambda: _cpm_views_from_snapshot(snapshot, not_computed))
        if cpm_views_list is not None:
            try:
                cpm_read_at = datetime.datetime.fromisoformat(snapshot["readAt"])
                if cpm_read_at.tzinfo is None:
                    cpm_read_at = cpm_read_at.replace(tzinfo=datetime.timezone.utc)
            except (KeyError, ValueError, TypeError):
                cpm_read_at = lifecycle_computed
            cpm_fleets = sorted({
                r.get("fleet_id") for r in snapshot.get("monthly", []) if r.get("fleet_id")
            })

    # Publish.  CPM always uses cost_views_root (G6-D2: CPM has its own manifest
    # root so lifecycle failures never block CPM and vice versa, even when the
    # two window numbers are equal).
    cpm_root = lifecycle_cache.cost_views_root(cost_window)

    # Lifecycle + series.
    if life_views is not None:
        life_fleets = sorted(_rows_by_fleet(rows.get("lifecycle", [])))
        def _pub_life() -> None:
            lifecycle_cache.publish(
                lifecycle_window, life_views, computed_at=lifecycle_computed,
                kinds=life_kinds, fleets=life_fleets,
            )
            published_windows.append(lifecycle_window)
        _attempt(_pub_life)

    # CPM — always separate root, always computed_at=lifecycle_computed so
    # the manifest timestamp is the refresh time, not the snapshot's readAt.
    # The snapshot's readAt lives in the view body as snapshotReadAt (G6-D2).
    # Also recorded in the manifest as snapshotReadAt so that routes for a
    # fleet not listed in the manifest can answer with the correct computedAt.
    if cpm_views_list is not None:
        cpm_snapshot_read_at = cpm_read_at.isoformat() if cpm_read_at is not None else None
        def _pub_cpm() -> None:
            lifecycle_cache.publish(
                cost_window, cpm_views_list, computed_at=lifecycle_computed,
                kinds=[lifecycle_cache.KIND_CPM],
                fleets=cpm_fleets,
                root=cpm_root,
                extra={"snapshotReadAt": cpm_snapshot_read_at} if cpm_snapshot_read_at else None,
            )
            published_cpm_windows.append(cost_window)
        _attempt(_pub_cpm)

    if failures:
        raise failures[0]

    pruned = sum(
        lifecycle_cache.prune(window, deadline=deadline, clock=clock)
        for window in published_windows
    ) + sum(
        lifecycle_cache.prune(window, deadline=deadline, clock=clock,
                              root=lifecycle_cache.cost_views_root(window))
        for window in published_cpm_windows
    )
    lifecycle_rows = rows.get("lifecycle", [])
    tire_rows = rows.get("tire", [])
    return {
        "costRows": len(lifecycle_rows),
        "tireHealthRows": len(tire_rows),
        "computedAt": lifecycle_computed.isoformat(),
        "notComputed": not_computed,
        "generationsPruned": pruned,
    }


def _lifecycle_view(
    fleet_id: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """``(facts, monthly trend, computedAt)`` for the scope, from the published view.

    A fleet the current manifest does not list has no cost rows: empty, not
    portal-wide. Raises ``lifecycle_cache.ViewUnavailable`` when there is no
    usable view, including a fleet view holding a fact stamped with another
    fleet.
    """
    manifest = lifecycle_cache.load_manifest(
        _lifecycle_window_months(), kind=lifecycle_cache.KIND_LIFECYCLE
    )
    computed_at = manifest["computedAt"]
    if fleet_id is not None and fleet_id not in manifest["fleets"]:
        return [], [], computed_at
    view = lifecycle_cache.load_view(
        manifest, lifecycle_cache.KIND_LIFECYCLE, lifecycle_cache.scope_name(fleet_id),
        scope={"fleetId": fleet_id},
    )
    if view.get("notComputed") is True:
        raise LifecycleScopeNotComputed("lifecycle")
    facts = view.get("facts")
    trend = view.get("fleetMonthlyTrend")
    if (
        not isinstance(facts, list) or not all(isinstance(f, dict) for f in facts)
        or not isinstance(trend, list) or not all(isinstance(t, dict) for t in trend)
        or view.get("maxHorizonMonths") != lifecycle.MAX_HORIZON_MONTHS
        or (fleet_id is not None and any(f.get("scopeFleetId") != fleet_id for f in facts))
    ):
        raise lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_UNEXPECTED_SHAPE, computed_at)
    return facts, trend, computed_at


def _empty_cpm_results() -> dict[str, Any]:
    """CPM results for an unknown fleet or empty scope (all groups empty, never 503)."""
    _empty_group = lambda group_by: {"groupBy": group_by, "data": [], "provenance": "unknown"}  # noqa: E731
    return {
        "vehicle": _empty_group("vehicle"),
        "oem": _empty_group("oem"),
        "model": _empty_group("model"),
        "fleet": _empty_group("fleet"),
        "outliers": {"data": [], "fleetMeanCpm": 0.0, "provenance": "unknown"},
        "cost_summary": {
            "dataMonth": None, "summary": None, "breakdown": None,
            "trend": [], "provenance": "unknown",
        },
        "energy": {
            "dataMonth": None, "summary": None, "fleets": [], "vehicles": [],
            "energyOutlierCount": 0, "provenance": "unknown",
        },
        "energyUnavailable": None,
    }


def _cpm_view(fleet_id: str | None) -> tuple[dict[str, Any], str]:
    """``(the CPM results, computedAt)`` for the scope (CPM window).

    Results dict keys: vehicle, oem, fleet, outliers, cost_summary (always), and
    model when the view was built from a snapshot whose rows carry it.
    All are either None (not computed) or a dict.
    computedAt is the snapshot's snapshotReadAt stored in the view body (G6-D2).
    """
    manifest = lifecycle_cache.load_manifest(
        _window_months(), kind=lifecycle_cache.KIND_CPM,
        root=lifecycle_cache.cost_views_root(_window_months()),
    )
    computed_at = manifest["computedAt"]
    if fleet_id is not None and fleet_id not in manifest["fleets"]:
        # Use snapshotReadAt from the manifest (G6-D2, call 19): for an unlisted
        # fleet the view body was never written, so fall back to the manifest's
        # snapshotReadAt (the time the numbers left ADP), not the refresh time.
        snap_read_at = manifest.get("snapshotReadAt")
        return _empty_cpm_results(), snap_read_at or computed_at
    view = lifecycle_cache.load_view(
        manifest, lifecycle_cache.KIND_CPM, lifecycle_cache.scope_name(fleet_id),
        scope={"fleetId": fleet_id},
    )
    # snapshotReadAt is stored in the view body so CPM routes return when the
    # numbers left ADP (G6-D2), not when the refresh ran.
    computed_at = view.get("snapshotReadAt") or computed_at
    results = view.get("results")
    if not isinstance(results, dict) or not all(
        k in results and (results[k] is None or isinstance(results[k], dict))
        for k in _CPM_RESULT_KEYS
    ):
        raise lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_UNEXPECTED_SHAPE, computed_at)
    # "model" is optional (absent in views from before it existed), but when
    # present it has the same shape as the other groupings.
    if "model" in results and not (results["model"] is None or isinstance(results["model"], dict)):
        raise lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_UNEXPECTED_SHAPE, computed_at)
    return results, computed_at


class LifecycleScopeNotComputed(ValueError):
    """The refresh could not compute this scope's facts; a 500, as it was per request."""


class CpmGroupingNotComputed(ValueError):
    """The refresh could not compute this grouping; a 500, as it was per request."""


def _cpm_result(results: dict[str, Any], key: str) -> dict[str, Any]:
    result = results[key]
    if result is None:
        raise CpmGroupingNotComputed(key)
    return dict(result)


def _vehicle_series(
    vehicle_id: str, fleet_id: str | None,
) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
    """``(cost rows, vehicle fields, computedAt)`` for one vehicle, from one series shard.

    The rows are the lifecycle window's, narrowed to ``fleet_id``. The vehicle
    fields are its ``purchasePrice`` and ``provenance`` as the refresh read them
    (``{}`` when it has no vehicle row), from the same shard and generation as the
    rows and as the landing page's facts. A shard without ``vehicleMeta`` was
    published by code from before it carried one: not computed yet, and the next
    refresh writes it.
    """
    manifest = lifecycle_cache.load_manifest(
        _lifecycle_window_months(), kind=lifecycle_cache.KIND_SERIES
    )
    computed_at = manifest["computedAt"]
    shard = lifecycle_cache.series_shard(vehicle_id)
    view = lifecycle_cache.load_view(
        manifest, lifecycle_cache.KIND_SERIES, lifecycle_cache.series_shard_name(shard),
        scope={"shard": shard},
    )
    vehicles = view.get("vehicles")
    rows = vehicles.get(vehicle_id, []) if isinstance(vehicles, dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_UNEXPECTED_SHAPE, computed_at)
    if "vehicleMeta" not in view:
        raise lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_NOT_COMPUTED, computed_at)
    metas = view["vehicleMeta"]
    # The refresh writes an entry for every vehicle in the shard: `{}` means "no
    # vehicle row" (defaults apply); a missing entry means a malformed shard.
    if not isinstance(metas, dict) or (rows and vehicle_id not in metas):
        raise lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_UNEXPECTED_SHAPE, computed_at)
    meta = metas.get(vehicle_id, {})
    if not isinstance(meta, dict):
        raise lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_UNEXPECTED_SHAPE, computed_at)
    if fleet_id is not None:
        rows = [r for r in rows if r.get("fleetId") == fleet_id]
    return rows, meta, computed_at


def _view_unavailable(exc: "lifecycle_cache.ViewUnavailable") -> dict[str, Any]:
    """503 at once, with the reason, instead of an Athena read past API Gateway's 29 s."""
    _LOG.warning("fleet-intelligence view unavailable: %s", exc.reason)
    return {
        "statusCode": 503,
        "headers": {**_CORS, "Retry-After": str(_RETRY_AFTER_SECONDS)},
        "body": json.dumps({
            "available": False,  # G6-4: additive
            "error": _UNAVAILABLE_MESSAGE,
            "reason": exc.reason,
            "lastComputedAt": exc.last_computed_at,
        }),
    }


# --------------------------------------------------------------------------- #
# Refresh health metrics (issue 2026-10-06-fi-refresh-has-no-alarm)
#
# One CloudWatch embedded-metric (EMF) record per refresh run, success or
# failure, read by the three refresh alarms in deployment/stacks/ui_stack.py
# (refresh failing, scopes not computed, views going stale). Printed to stdout:
# with the Lambda's Text log format a line written through `logging` gets a
# "[LEVEL]\t<time>\t<request id>\t" prefix, and CloudWatch only extracts metrics
# from a log event that is the JSON object alone. A run that never gets here (the
# Lambda killed at its timeout, a disabled schedule) writes no record, which the
# staleness alarm treats as breaching. The stack test pins these names, the
# namespace and the dimension against the alarms, so neither side can be renamed
# alone.
# --------------------------------------------------------------------------- #
_METRICS_NAMESPACE = "CMS/FleetIntelligence"
_METRIC_REFRESH_SUCCEEDED = "LifecycleRefreshSucceeded"
_METRIC_REFRESH_FAILED = "LifecycleRefreshFailed"
_METRIC_SCOPES_NOT_COMPUTED = "LifecycleScopesNotComputed"
_METRIC_REFRESH_SECONDS = "LifecycleRefreshSeconds"
_METRIC_RECALL_SUCCEEDED = "RecallRefreshSucceeded"
_METRIC_RECALL_FAILED = "RecallRefreshFailed"
_METRIC_RECALL_INDEX_FAILED = "RecallIndexFailed"
_METRIC_WARRANTY_SUCCEEDED = "WarrantyRefreshSucceeded"
_METRIC_WARRANTY_FAILED = "WarrantyRefreshFailed"


def _emit_refresh_metrics(*, succeeded: bool, scopes_not_computed: int, seconds: float) -> None:
    """Print this run's EMF record. Never raises: metrics must not change the refresh's outcome.

    ``Stage`` is the dimension the alarms filter on; it is ``ADP_STAGE``, which the
    stack sets to the CMS stage (``fi_stage``) for this function.
    """
    import time as _time  # noqa: PLC0415

    try:
        record = {
            "_aws": {
                "Timestamp": int(_time.time() * 1000),
                "CloudWatchMetrics": [{
                    "Namespace": _METRICS_NAMESPACE,
                    "Dimensions": [["Stage"]],
                    "Metrics": [
                        {"Name": _METRIC_REFRESH_SUCCEEDED, "Unit": "Count"},
                        {"Name": _METRIC_REFRESH_FAILED, "Unit": "Count"},
                        {"Name": _METRIC_SCOPES_NOT_COMPUTED, "Unit": "Count"},
                        {"Name": _METRIC_REFRESH_SECONDS, "Unit": "Seconds"},
                    ],
                }],
            },
            "Stage": os.environ.get("ADP_STAGE") or "unknown",
            _METRIC_REFRESH_SUCCEEDED: 1 if succeeded else 0,
            _METRIC_REFRESH_FAILED: 0 if succeeded else 1,
            _METRIC_SCOPES_NOT_COMPUTED: int(scopes_not_computed),
            _METRIC_REFRESH_SECONDS: round(max(float(seconds), 0.0), 3),
        }
        print(json.dumps(record, separators=(",", ":")), flush=True)
    except Exception as exc:  # noqa: BLE001 — a metrics failure must not fail or mask the refresh
        _LOG.warning("refresh metrics not emitted: %s", type(exc).__name__)


def _refresh_lifecycle_cache(*, _start: float | None = None) -> dict[str, Any]:
    """Scheduled entry point: rebuild the precomputed views.

    ``_start`` is the monotonic clock value from handler() at event receipt.
    ``_refresh_deadline`` turns it into a wall-clock deadline, forwarded to the
    Athena reads so the combined time of API calls + polling cannot exceed the
    Lambda timeout, even when call overhead dominates poll-sleep time.

    Failures raise so the Lambda Errors metric counts them, but with only the
    exception TYPE in the message: Athena errors echo query literals, and the
    Lambda runtime logs a raised exception's message verbatim.

    Every run, success or failure, prints one EMF record (``_emit_refresh_metrics``)
    for the refresh alarms. ``not_computed`` is owned here, so a failed run still
    reports the scopes it could not compute before it failed.
    """
    # Derive deadline from handler start (or now as a fallback).
    start = _start if _start is not None else _monotonic()
    _deadline = _refresh_deadline(start)
    not_computed: list[str] = []

    try:
        result = _rebuild_views(deadline=_deadline, clock=_monotonic, not_computed=not_computed)
    except Exception as exc:  # noqa: BLE001
        _LOG.error(
            "lifecycle cache refresh failed: %s\n%s",
            type(exc).__name__,
            "".join(traceback.format_tb(exc.__traceback__)),
        )
        _emit_refresh_metrics(
            succeeded=False, scopes_not_computed=len(not_computed),
            seconds=_monotonic() - start,
        )
        raise RuntimeError(
            f"lifecycle cache refresh failed: {type(exc).__name__}"
        ) from None
    _emit_refresh_metrics(
        succeeded=True, scopes_not_computed=len(result["notComputed"]),
        seconds=_monotonic() - start,
    )
    _LOG.info(
        "lifecycle cache refreshed: costRows=%d tireHealthRows=%d notComputed=%d "
        "generationsPruned=%d computedAt=%s",
        result["costRows"], result["tireHealthRows"], len(result["notComputed"]),
        result["generationsPruned"], result["computedAt"],
    )
    out = {"status": "refreshed", "costRows": result["costRows"], "computedAt": result["computedAt"]}
    if result["notComputed"]:
        out["notComputed"] = result["notComputed"]
    return out


def _utcnow() -> datetime.datetime:
    """Current UTC time. Tests patch this symbol."""
    return datetime.datetime.now(datetime.timezone.utc)


def _emit_recall_refresh_metrics(
    *, recall_ok: bool, warranty_ok: bool, index_failed: bool | None = None,
) -> None:
    """EMF record for one recall/warranty refresh run. Never raises.

    ``index_failed`` is the recall campaign index outcome (SDV OTA D-223a): True when its
    build or put failed, False when it was written or superseded, None when it was skipped
    because the recall publish failed. None leaves ``RecallIndexFailed`` out of the record:
    the recall failure is already counted, and a 0 there would read as a healthy index.
    """
    import time as _time  # noqa: PLC0415
    try:
        metrics = [
            {"Name": _METRIC_RECALL_SUCCEEDED, "Unit": "Count"},
            {"Name": _METRIC_RECALL_FAILED, "Unit": "Count"},
            {"Name": _METRIC_WARRANTY_SUCCEEDED, "Unit": "Count"},
            {"Name": _METRIC_WARRANTY_FAILED, "Unit": "Count"},
        ]
        record: dict[str, Any] = {
            "_aws": {
                "Timestamp": int(_time.time() * 1000),
                "CloudWatchMetrics": [{"Namespace": _METRICS_NAMESPACE, "Dimensions": [["Stage"]],
                                       "Metrics": metrics}],
            },
            "Stage": os.environ.get("ADP_STAGE") or "unknown",
            _METRIC_RECALL_SUCCEEDED: 1 if recall_ok else 0,
            _METRIC_RECALL_FAILED: 0 if recall_ok else 1,
            _METRIC_WARRANTY_SUCCEEDED: 1 if warranty_ok else 0,
            _METRIC_WARRANTY_FAILED: 0 if warranty_ok else 1,
        }
        if index_failed is not None:
            metrics.append({"Name": _METRIC_RECALL_INDEX_FAILED, "Unit": "Count"})
            record[_METRIC_RECALL_INDEX_FAILED] = 1 if index_failed else 0
        print(json.dumps(record, separators=(",", ":")), flush=True)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("recall refresh metrics not emitted: %s", type(exc).__name__)


def _scan_vehicles_dedup_map(ddb_client: Any, table_name: str) -> dict[str, tuple[str | None, str]]:
    """VIN → (vehicleId | None, fleetId); None when a VIN maps to > 1 registry row (G6-17).

    A duplicate VIN means two enrolled vehicles share the same vin — the safe choice
    is `vehicle_id=None` (unknown) rather than a guess.  A single scan is sufficient
    since the vehicles table is small (O(100) rows on production).
    """
    seen_ids: dict[str, list[str]] = {}   # vin → [vehicleId, ...]
    fid_for: dict[str, str] = {}          # vin → fleetId (last seen; OK for null vids)
    kwargs: dict[str, Any] = {
        "TableName": table_name,
        "ProjectionExpression": "vehicleId, vin, fleetId",
    }
    while True:
        resp = ddb_client.scan(**kwargs)
        for item in resp.get("Items", []):
            vin_val = (item.get("vin") or {}).get("S", "")
            vid_val = (item.get("vehicleId") or {}).get("S", "")
            fid_val = (item.get("fleetId") or {}).get("S", "")
            if vin_val and vid_val:
                seen_ids.setdefault(vin_val, []).append(vid_val)
                fid_for[vin_val] = fid_val
        if not resp.get("LastEvaluatedKey"):
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    dups = sum(1 for ids in seen_ids.values() if len(ids) > 1)
    if dups:
        _LOG.warning("vehicle_id set to None for %d VIN(s) with duplicate registry rows", dups)
    return {
        vin: (ids[0] if len(ids) == 1 else None, fid_for.get(vin, ""))
        for vin, ids in seen_ids.items()
    }


def _fill_vehicle_ids(cache: dict, vin_map: dict) -> None:
    """Fill vehicle_id in-place for all list fields in a recall/warranty cache dict."""
    for field in ("cohort", "vehicle_status", "coverage", "claims", "candidates"):
        for row in cache.get(field) or []:
            row["vehicle_id"] = vin_map.get(row.get("vin", ""), (None, None))[0]


def _recall_publish_views(cache: dict, kind: str) -> tuple[list, list, datetime.datetime]:
    """(publish views list, sorted fleet_ids, computed_at) from a recall/warranty cache."""
    slices = recall_source.slice_cache(cache)
    try:
        computed_at = datetime.datetime.fromisoformat(cache.get("computed_at", ""))
    except (ValueError, TypeError):
        computed_at = _utcnow()
    if computed_at.tzinfo is None:
        computed_at = computed_at.replace(tzinfo=datetime.timezone.utc)
    views = []
    for name, scope_or_fid, body in slices:
        if name == "all":
            scope: dict[str, Any] = {"fleetId": None}
        elif name.startswith("vin-shard-"):
            scope = {"shard": int(name[len("vin-shard-"):])}
        else:
            scope = {"fleetId": scope_or_fid}
        views.append((kind, name, scope, body))
    fleets = sorted({r["fleet_id"] for r in cache.get("cohort") or [] if r.get("fleet_id")})
    return views, fleets, computed_at


def _refresh_recall_cache(*, _start: float | None = None) -> dict[str, Any]:
    """Rebuild recall and warranty precomputed views independently (G6-11).

    Each group publishes to its own root; a failure in one leaves the other
    publishing normally. Raises only when both groups fail.
    G6-17: recall group gets at most half the overall budget so warranty always
    starts with time remaining regardless of recall's outcome.
    """
    import boto3  # noqa: PLC0415
    start = _start if _start is not None else _monotonic()
    deadline = _refresh_deadline(start)
    # G6-17: recall gets half the budget; warranty gets the rest up to the overall deadline
    recall_deadline = start + (deadline - start) / 2
    kw_recall: dict[str, Any] = {"deadline": recall_deadline, "clock": _monotonic}
    kw_warranty: dict[str, Any] = {"deadline": deadline, "clock": _monotonic}
    recall_ok = False
    warranty_ok = False
    recall_err: BaseException | None = None
    warranty_err: BaseException | None = None

    def _clients_recall() -> tuple[Any, Any]:
        s = boto3.session.Session()
        return s.client("athena", region_name=os.environ.get("ADP_REGION")), s.client("dynamodb")

    # --- recall group ---
    index_rows: list = []
    recall_computed_at: str | None = None
    try:
        athena, ddb = _clients_recall()
        cache = recall_source.read_recall_group(athena, index_rows=index_rows, **kw_recall)
        recall_computed_at = cache.get("computed_at")
        vin_map = _scan_vehicles_dedup_map(ddb, os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE))
        _fill_vehicle_ids(cache, vin_map)
        views, fleets, computed_at = _recall_publish_views(cache, lifecycle_cache.KIND_RECALL)
        root = lifecycle_cache.recall_views_root()
        lifecycle_cache.publish(0, views, computed_at=computed_at, kinds=[lifecycle_cache.KIND_RECALL], fleets=fleets, root=root)
        lifecycle_cache.prune(0, root=root)
        recall_ok = True
    except Exception as exc:  # noqa: BLE001
        _LOG.error("recall cache refresh failed: %s\n%s", type(exc).__name__, "".join(traceback.format_tb(exc.__traceback__)))
        recall_err = exc

    # --- recall campaign index (SDV OTA D-223a): only after the recall publish succeeded ---
    index_status = "skipped"
    if recall_ok:
        try:
            index_doc = recall_source.build_campaign_index(index_rows, recall_computed_at)
            index_status = "ok" if lifecycle_cache.publish_recall_campaign_index(index_doc) else "superseded"
        except Exception as exc:  # noqa: BLE001 - the recall views stay published; OTA refuses on a stale index
            _LOG.error("recall campaign index not written: %s\n%s", type(exc).__name__,
                       "".join(traceback.format_tb(exc.__traceback__)))
            index_status = "failed"

    # --- warranty group ---
    try:
        athena, ddb = _clients_recall()
        cache = recall_source.read_warranty_group(athena, **kw_warranty)
        vin_map = _scan_vehicles_dedup_map(ddb, os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE))
        _fill_vehicle_ids(cache, vin_map)
        views, fleets, computed_at = _recall_publish_views(cache, lifecycle_cache.KIND_WARRANTY)
        root = lifecycle_cache.warranty_views_root()
        lifecycle_cache.publish(0, views, computed_at=computed_at, kinds=[lifecycle_cache.KIND_WARRANTY], fleets=fleets, root=root)
        lifecycle_cache.prune(0, root=root)
        warranty_ok = True
    except Exception as exc:  # noqa: BLE001
        _LOG.error("warranty cache refresh failed: %s\n%s", type(exc).__name__, "".join(traceback.format_tb(exc.__traceback__)))
        warranty_err = exc

    _emit_recall_refresh_metrics(
        recall_ok=recall_ok, warranty_ok=warranty_ok,
        index_failed=None if index_status == "skipped" else index_status == "failed",
    )
    if not recall_ok and not warranty_ok:
        raise RuntimeError(
            f"recall cache refresh failed: recall={type(recall_err).__name__} "
            f"warranty={type(warranty_err).__name__}"
        ) from None
    status = "refreshed" if (recall_ok and warranty_ok) else "partial"
    return {
        "status": status,
        "recall": {"status": "ok"} if recall_ok else {"status": "failed"},
        "warranty": {"status": "ok"} if warranty_ok else {"status": "failed"},
        "recall_index": {"status": index_status},
    }


def _scan_all_items(table: Any) -> list[Any]:
    """Every item in *table*, following LastEvaluatedKey.

    The PM routes read one scan page, so a schedules table past 1 MB would
    undercount compliance with no sign of it. The first call passes no
    arguments so existing single-page test doubles (``scan = lambda: ...``)
    keep working.
    """
    resp = table.scan()
    items = list(resp.get("Items", []))
    # `isinstance` keeps a non-dict test double (MagicMock, whose .get() is
    # always truthy) from looping forever; boto3 always returns a dict.
    while isinstance(resp, dict) and resp.get("LastEvaluatedKey"):
        resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    return items


def _recall_slice(
    kind: str,
    *,
    fleet_id: str | None = None,
    vin: str | None = None,
    s3_client: Any = None,
) -> dict[str, Any]:
    """Load one recall or warranty cache slice. Raises lifecycle_cache.ViewUnavailable."""
    root = (
        lifecycle_cache.recall_views_root() if kind == lifecycle_cache.KIND_RECALL
        else lifecycle_cache.warranty_views_root()
    )
    manifest = lifecycle_cache.load_manifest(
        0, kind=kind, root=root,
        max_age_seconds=recall_source.RECALL_MAX_AGE_SECONDS,
        s3_client=s3_client,
    )
    if vin is not None:
        shard = int.from_bytes(hashlib.sha256(vin.encode("utf-8")).digest()[:4], "big") % 16
        name = f"vin-shard-{shard:02d}"
        scope: dict[str, Any] = {"shard": shard}
    elif fleet_id is not None:
        name = lifecycle_cache.scope_name(fleet_id)
        scope = {"fleetId": fleet_id}
    else:
        name = "all"
        scope = {"fleetId": None}
    return lifecycle_cache.load_view(manifest, kind, name, scope=scope, s3_client=s3_client)


def _load_recall_cache(
    *, fleet_id: str | None = None, vin: str | None = None, s3_client: Any = None,
) -> dict[str, Any] | None:
    """Recall cache slice body, or None when unavailable."""
    try:
        return _recall_slice(lifecycle_cache.KIND_RECALL, fleet_id=fleet_id, vin=vin, s3_client=s3_client)
    except lifecycle_cache.ViewUnavailable:
        return None


def _load_warranty_cache(
    *, fleet_id: str | None = None, vin: str | None = None, s3_client: Any = None,
) -> dict[str, Any] | None:
    """Warranty cache slice body, or None when unavailable."""
    try:
        return _recall_slice(lifecycle_cache.KIND_WARRANTY, fleet_id=fleet_id, vin=vin, s3_client=s3_client)
    except lifecycle_cache.ViewUnavailable:
        return None


# --------------------------------------------------------------------------- #
# Fleet health (spec 2026-10-05-fi-fleet-health-stage-d D4, D6, D7, D9; design
# group7-notes.md G7-D1..D6). An hourly refresh publishes three view groups
# (faults, pm, findings), each under its own root and manifest so one group's
# failed run never hides another's views; the routes read them. Unavailable
# views answer `data: null` with a reason, never an empty list.
# --------------------------------------------------------------------------- #
_METRIC_HEALTH_SUCCEEDED = "HealthRefreshSucceeded"
_METRIC_HEALTH_FAILED = "HealthRefreshFailed"
# Spec 2026-10-06-fi-rebalancing-stage-e G7E-D7 — equal to rebalance_refresh's names.
_METRIC_REBALANCE_SUCCEEDED = rebalance_refresh.METRIC_REBALANCE_REFRESH_SUCCEEDED
_METRIC_REBALANCE_FAILED = rebalance_refresh.METRIC_REBALANCE_REFRESH_FAILED

def _emit_health_refresh_metrics(*, ok: dict[str, bool]) -> None:
    """EMF record for one health refresh run: succeeded only when every group published.

    Never raises; ``ui_stack.py``'s health refresh alarms read these names.
    """
    import time as _time  # noqa: PLC0415
    try:
        all_ok = bool(ok) and all(ok.values())
        record = {
            "_aws": {
                "Timestamp": int(_time.time() * 1000),
                "CloudWatchMetrics": [{"Namespace": _METRICS_NAMESPACE, "Dimensions": [["Stage"]], "Metrics": [
                    {"Name": _METRIC_HEALTH_SUCCEEDED, "Unit": "Count"},
                    {"Name": _METRIC_HEALTH_FAILED, "Unit": "Count"},
                ]}],
            },
            "Stage": os.environ.get("ADP_STAGE") or "unknown",
            _METRIC_HEALTH_SUCCEEDED: 1 if all_ok else 0,
            _METRIC_HEALTH_FAILED: 0 if all_ok else 1,
        }
        print(json.dumps(record, separators=(",", ":")), flush=True)
    except Exception as exc:  # noqa: BLE001 — metrics must not change the refresh's outcome
        _LOG.warning("health refresh metrics not emitted: %s", type(exc).__name__)


def _publish_health_group(group: str, views: list, fleets: list[str], computed_at: datetime.datetime) -> None:
    root = lifecycle_cache.health_views_root(group)
    lifecycle_cache.publish(
        0, [(lifecycle_cache.KIND_HEALTH, name, scope, body) for name, scope, body in views],
        computed_at=computed_at, kinds=[lifecycle_cache.KIND_HEALTH], fleets=fleets, root=root,
    )
    lifecycle_cache.prune(0, root=root)


def _refresh_health_cache(*, _start: float | None = None) -> dict[str, Any]:
    """Scheduled entry point (``refresh-health-cache``, hourly): rebuild the health views.

    Groups fail on their own (Stage C's recall/warranty pattern); raises only when every
    group failed, with exception TYPES only (Athena messages echo query literals).
    """
    import boto3  # noqa: PLC0415
    start = _start if _start is not None else _monotonic()
    deadline = _refresh_deadline(start)
    session = boto3.session.Session()
    athena = session.client("athena", region_name=os.environ.get("ADP_REGION"))
    ddb = session.client("dynamodb")
    computed = _utcnow()
    computed_iso = computed.isoformat()
    ok = {g: False for g in lifecycle_cache.HEALTH_GROUPS}
    errors: dict[str, str] = {}
    try:
        vin_map = _scan_vehicles_dedup_map(ddb, os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE))
    except Exception as exc:  # noqa: BLE001
        _LOG.error("health cache refresh failed: vehicles map %s\n%s", type(exc).__name__,
                   "".join(traceback.format_tb(exc.__traceback__)))
        _emit_health_refresh_metrics(ok=ok)
        raise RuntimeError(f"health cache refresh failed: {type(exc).__name__}") from None
    vehicle_ids = {vin: vid for vin, (vid, _fid) in vin_map.items()}
    try:
        managed = health_refresh.read_coverage(athena, deadline=deadline, clock=_monotonic)
    except Exception as exc:  # noqa: BLE001 — routes then say "coverage unknown", never "not covered"
        _LOG.warning("health coverage read failed: %s", type(exc).__name__)
        managed = None

    def _faults() -> None:
        faults, summary = health_refresh.read_faults(athena, vehicle_ids, deadline=deadline, clock=_monotonic)
        views = health_refresh.fault_group_views(faults, summary, computed_iso, managed,
                                                 scope_name=lifecycle_cache.scope_name)
        _publish_health_group("faults", views, health_refresh.fleets_of(faults, summary), computed)

    def _pm() -> None:
        pm_rows = health_refresh.read_pm(athena, vehicle_ids, deadline=deadline, clock=_monotonic)
        views = health_refresh.pm_group_views(pm_rows, computed_iso, managed,
                                              scope_name=lifecycle_cache.scope_name)
        _publish_health_group("pm", views, health_refresh.fleets_of(pm_rows), computed)

    def _findings() -> None:
        fleet_ids = sorted({fid for (_vid, fid) in vin_map.values() if fid})
        rows = health_refresh.read_health_findings(
            ddb, os.environ.get("AVX_FINDINGS_TABLE_NAME", ""), fleet_ids, vehicle_ids,
            now=computed, deadline=deadline, clock=_monotonic,
        )
        views = health_refresh.findings_group_views(rows, computed_iso, scope_name=lifecycle_cache.scope_name)
        _publish_health_group("findings", views, health_refresh.fleets_of(rows), computed)

    for group, fn in (("faults", _faults), ("pm", _pm), ("findings", _findings)):
        try:
            fn()
            ok[group] = True
        except Exception as exc:  # noqa: BLE001
            errors[group] = type(exc).__name__
            _LOG.error("health cache refresh failed: %s %s\n%s", group, type(exc).__name__,
                       "".join(traceback.format_tb(exc.__traceback__)))
    _emit_health_refresh_metrics(ok=ok)
    if not any(ok.values()):
        raise RuntimeError("health cache refresh failed: " + " ".join(
            f"{g}={errors.get(g)}" for g in lifecycle_cache.HEALTH_GROUPS)) from None
    return {
        "status": "refreshed" if all(ok.values()) else "partial",
        "computedAt": computed_iso,
        "groups": {g: ("ok" if ok[g] else "failed") for g in lifecycle_cache.HEALTH_GROUPS},
        "coverage": "ok" if managed is not None else "failed",
    }


# Population cache refresh (spec D, G8-D6)
_METRIC_POPULATION_SUCCEEDED = "PopulationRefreshSucceeded"
_METRIC_POPULATION_FAILED = "PopulationRefreshFailed"
# Spec 2026-10-27 D4 / T1.2b: ADP rollup refresh (hourly, artifact usable 26 h).
_METRIC_ADP_ROLLUP_SUCCEEDED = "AdpRollupRefreshSucceeded"
_METRIC_ADP_ROLLUP_FAILED = "AdpRollupRefreshFailed"


def _emit_population_refresh_metrics(*, succeeded: bool) -> None:
    """EMF record for one population refresh run. Never raises."""
    import time as _time  # noqa: PLC0415
    try:
        record = {
            "_aws": {
                "Timestamp": int(_time.time() * 1000),
                "CloudWatchMetrics": [{"Namespace": _METRICS_NAMESPACE, "Dimensions": [["Stage"]], "Metrics": [
                    {"Name": _METRIC_POPULATION_SUCCEEDED, "Unit": "Count"},
                    {"Name": _METRIC_POPULATION_FAILED, "Unit": "Count"},
                ]}],
            },
            "Stage": os.environ.get("ADP_STAGE") or "unknown",
            _METRIC_POPULATION_SUCCEEDED: 1 if succeeded else 0,
            _METRIC_POPULATION_FAILED: 0 if succeeded else 1,
        }
        print(json.dumps(record, separators=(",", ":")), flush=True)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("population refresh metrics not emitted: %s", type(exc).__name__)


def _emit_rebalance_refresh_metrics(*, succeeded: bool) -> None:
    """EMF record for one rebalance refresh run. Never raises."""
    import time as _time  # noqa: PLC0415
    try:
        record = {
            "_aws": {
                "Timestamp": int(_time.time() * 1000),
                "CloudWatchMetrics": [{"Namespace": _METRICS_NAMESPACE, "Dimensions": [["Stage"]], "Metrics": [
                    {"Name": _METRIC_REBALANCE_SUCCEEDED, "Unit": "Count"},
                    {"Name": _METRIC_REBALANCE_FAILED, "Unit": "Count"},
                ]}],
            },
            "Stage": os.environ.get("ADP_STAGE") or "unknown",
            _METRIC_REBALANCE_SUCCEEDED: 1 if succeeded else 0,
            _METRIC_REBALANCE_FAILED: 0 if succeeded else 1,
        }
        print(json.dumps(record, separators=(",", ":")), flush=True)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("rebalance refresh metrics not emitted: %s", type(exc).__name__)


def _emit_adp_rollup_refresh_metrics(*, succeeded: bool) -> None:
    """EMF record for one ADP rollup refresh run. Never raises."""
    import time as _time  # noqa: PLC0415
    try:
        record = {
            "_aws": {
                "Timestamp": int(_time.time() * 1000),
                "CloudWatchMetrics": [{"Namespace": _METRICS_NAMESPACE, "Dimensions": [["Stage"]], "Metrics": [
                    {"Name": _METRIC_ADP_ROLLUP_SUCCEEDED, "Unit": "Count"},
                    {"Name": _METRIC_ADP_ROLLUP_FAILED, "Unit": "Count"},
                ]}],
            },
            "Stage": os.environ.get("ADP_STAGE") or "unknown",
            _METRIC_ADP_ROLLUP_SUCCEEDED: 1 if succeeded else 0,
            _METRIC_ADP_ROLLUP_FAILED: 0 if succeeded else 1,
        }
        print(json.dumps(record, separators=(",", ":")), flush=True)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("adp rollup refresh metrics not emitted: %s", type(exc).__name__)


def _rebalance_fleet_gate(route: str, fleet_id: str) -> dict[str, Any] | None:
    """None when ``fleet_id``'s fleet record is rental-typed (proceed to load the view).

    A non-rental fleet (depot kind, neither kind, absent record, or no ``fleetType``) gets
    the depot response for the route; a record that can't be read gets ``unavailable``
    (``read_failed``), never a guess either way. Called by ``/demand`` and ``/gaps`` only
    after ``_authorize_or_403`` admitted the caller for this fleet.
    (``/utilization`` handles fleet kinds directly; it needs the kind to choose its view.)
    """
    try:
        rental = rebalance_source.fleet_has_rebalancing(
            fleet_id, _table, os.environ.get("FLEETS_TABLE_NAME", _FLEETS_TABLE)
        )
    except rebalance_source.FleetTypeUnavailable as exc:
        _LOG.error("rebalancing fleet type unreadable on /%s: %s", route, exc)
        return _ok(rebalance_source.unavailable_response(lifecycle_cache.REASON_READ_FAILED))
    if rental:
        return None
    return _ok(rebalance_source.depot_response(route, fleet_id))


def _refresh_rebalance_cache(*, _start: float | None = None) -> dict[str, Any]:
    """Scheduled entry point (``refresh-rebalance-cache``, daily at 06:40 UTC).

    Builds the rebalance views for every rental- or depot-typed fleet that has vehicles
    (G7E-D2, D3, G9-D4; issue 2026-10-21-fi-rebalance-fleets-by-type).  Raises with
    exception TYPE names only; never echoes Athena literals.
    The vehicles map is built once from a full scan, matching the health-cache pattern; the
    fleets to build come from it, one fleets-table GetItem each (``partition_fleet_kinds``).
    A fleet record that can't be read fails the refresh before any Athena read.
    With no rental or depot fleet the run makes no Athena query and returns status
    ``no_rebalance_fleets``.  When rental fleets are present and all four rental reads fail,
    the refresh raises regardless of the depot read outcome (G9-D9).  The result's ``fleets``
    names the rental and depot fleets built.
    """
    import boto3  # noqa: PLC0415
    start = _start if _start is not None else _monotonic()
    deadline = _refresh_deadline(start)
    session = boto3.session.Session()
    athena = session.client("athena", region_name=os.environ.get("ADP_REGION"))
    ddb = session.client("dynamodb")
    computed = _utcnow()

    try:
        vin_map = _scan_vehicles_dedup_map(ddb, os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE))
    except Exception as exc:  # noqa: BLE001
        _LOG.error(
            "rebalance cache refresh failed: vehicles map %s\n%s",
            type(exc).__name__,
            "".join(traceback.format_tb(exc.__traceback__)),
        )
        _emit_rebalance_refresh_metrics(succeeded=False)
        raise RuntimeError(f"rebalance cache refresh failed: {type(exc).__name__}") from None

    vehicles_map = {vin: vid for vin, (vid, _fid) in vin_map.items()}

    try:
        fleet_ids, depot_fleet_ids = rebalance_source.partition_fleet_kinds(
            ddb,
            os.environ.get("FLEETS_TABLE_NAME", _FLEETS_TABLE),
            [fid for (_vid, fid) in vin_map.values()],
        )
    except rebalance_source.FleetTypeUnavailable as exc:
        _LOG.error("rebalance cache refresh failed: fleet types %s", exc)
        _emit_rebalance_refresh_metrics(succeeded=False)
        raise RuntimeError("rebalance cache refresh failed: FleetTypeUnavailable") from None

    with_vehicles = {fid for (_vid, fid) in vin_map.values() if isinstance(fid, str) and fid}
    _LOG.info(
        "rebalance refresh fleets: %d rental, %d depot of %d with vehicles: %s",
        len(fleet_ids), len(depot_fleet_ids), len(with_vehicles),
        ",".join(sorted(fleet_ids + depot_fleet_ids)),
    )
    if not fleet_ids and not depot_fleet_ids:
        # Nothing to build: no Athena query, and a distinct status (no views for either kind).
        _LOG.warning("rebalance refresh: no fleet (rental or depot) has vehicles; no views built")
        _emit_rebalance_refresh_metrics(succeeded=True)
        return {"status": "no_rebalance_fleets", "computedAt": computed.isoformat(), "fleets": []}

    def _pub(fleet_ids: list[str], views: list) -> None:
        root = lifecycle_cache.rebalance_views_root()
        lifecycle_cache.publish(
            0,
            [(lifecycle_cache.KIND_REBALANCE, name, scope, body) for name, scope, body in views],
            computed_at=computed,
            kinds=[lifecycle_cache.KIND_REBALANCE],
            fleets=fleet_ids,
            root=root,
        )
        lifecycle_cache.prune(0, root=root)

    try:
        result = rebalance_refresh.refresh_rebalance_cache(
            athena, ddb,
            fleet_ids=fleet_ids,
            depot_fleet_ids=depot_fleet_ids,
            locations_table=os.environ.get("FLEET_LOCATIONS_TABLE_NAME", _FLEET_LOCATIONS_TABLE),
            vehicles_map=vehicles_map,
            now=computed,
            deadline=deadline,
            clock=_monotonic,
            publish=_pub,
        )
    except RuntimeError:
        _emit_rebalance_refresh_metrics(succeeded=False)
        raise
    except Exception as exc:  # noqa: BLE001
        _LOG.error(
            "rebalance cache refresh failed: %s\n%s",
            type(exc).__name__,
            "".join(traceback.format_tb(exc.__traceback__)),
        )
        _emit_rebalance_refresh_metrics(succeeded=False)
        raise RuntimeError(f"rebalance cache refresh failed: {type(exc).__name__}") from None

    _emit_rebalance_refresh_metrics(succeeded=(result.get("status") == "refreshed"))
    return {**result, "fleets": sorted(fleet_ids + depot_fleet_ids)}


def _refresh_population_cache(*, _start: float | None = None) -> dict[str, Any]:
    """Scheduled entry point (``refresh-population-cache``, hourly): rebuild population caches."""
    import boto3  # noqa: PLC0415
    start = _start if _start is not None else _monotonic()
    deadline = _refresh_deadline(start)
    session = boto3.session.Session()
    athena = session.client("athena", region_name=os.environ.get("ADP_REGION"))
    ddb = session.client("dynamodb")
    s3 = session.client("s3")
    computed = _utcnow()
    try:
        result = population_refresh.refresh_population_cache(
            athena_client=athena, ddb_client=ddb, s3_client=s3,
            findings_table=os.environ.get("AVX_FINDINGS_TABLE_NAME", ""),
            now=computed, deadline=deadline, clock=_monotonic,
        )
    except RuntimeError:
        _emit_population_refresh_metrics(succeeded=False)
        raise
    _emit_population_refresh_metrics(succeeded=(result["status"] == "refreshed"))
    return result



def _health_views(group: str, dataset: str, *, fleet_id: str | None = None,
                  shard: int | None = None) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """(view, coverage view or None) for one dataset and scope. Raises ViewUnavailable.

    A fleet absent from the manifest's ``fleets`` has no rows anywhere in the group (the
    refresh read the whole source), so it gets an empty, fresh view rather than a miss.
    """
    root = lifecycle_cache.health_views_root(group)
    manifest = lifecycle_cache.load_manifest(
        0, kind=lifecycle_cache.KIND_HEALTH, root=root,
        max_age_seconds=health_source.HEALTH_MAX_AGE_SECONDS,
    )
    synthesized = shard is None and fleet_id is not None and fleet_id not in manifest["fleets"]
    if synthesized:
        view: dict[str, Any] = {
            "computed_at": manifest["computedAt"], "generation": manifest["generation"],
            "provenance": health_source.PROVENANCE, "items": [],
        }
    else:
        name = health_refresh.view_name(dataset, fleet_id=fleet_id, shard=shard,
                                        scope_name=lifecycle_cache.scope_name)
        scope = health_refresh.view_scope(dataset, fleet_id=fleet_id, shard=shard)
        view = lifecycle_cache.load_view(manifest, lifecycle_cache.KIND_HEALTH, name, scope=scope)
    coverage = None
    if group in ("faults", "pm"):
        try:
            coverage = lifecycle_cache.load_view(
                manifest, lifecycle_cache.KIND_HEALTH, "coverage-all", scope={"dataset": "coverage"},
            )
        except lifecycle_cache.ViewUnavailable:
            coverage = None
    if synthesized and dataset == "summary" \
            and health_source._coverage_fields(coverage, fleet_id)["fleetCovered"] is True:
        # A covered fleet with no rows anywhere has zero vehicles in every band (G7F1.3). An
        # uncovered fleet, or unknown coverage, keeps the bands unknown (cycle 2 A-W1).
        view["openVehiclesByBand"] = health_refresh.open_vehicles_by_band([])
    return view, coverage


def _health_unavailable(claims: dict[str, Any], fleet_id: str | None,
                        exc: lifecycle_cache.ViewUnavailable) -> dict[str, Any]:
    allowed, _ = _auth.authorize_fleet_scope(claims, fleet_id)
    if not allowed:
        return _err(403, "Not authorized for the requested fleet scope")
    return _ok(health_source.build_unavailable_response(exc.reason, exc.last_computed_at))


def _handle_faults_get(qs: dict[str, str], claims: dict[str, Any]) -> dict[str, Any]:
    """GET /faults (fleet-health-api.md § 1.1)."""
    fleet_id = _fleet_scope(qs)
    try:
        view, coverage = _health_views("faults", "faults", fleet_id=fleet_id)
    except lifecycle_cache.ViewUnavailable as exc:
        return _health_unavailable(claims, fleet_id, exc)
    return health_source.get_faults(
        claims, fleet_id, view, code=qs.get("code"), severity=qs.get("severity"),
        model=qs.get("model"), model_year=qs.get("modelYear"), status=qs.get("status"),
        page_token=qs.get("pageToken"), limit=qs.get("limit"), coverage=coverage,
    )


def _handle_faults_summary_get(qs: dict[str, str], claims: dict[str, Any]) -> dict[str, Any]:
    """GET /faults/summary (§ 1.2); grounded counts from CMS's groundings table."""
    fleet_id = _fleet_scope(qs)
    try:
        view, coverage = _health_views("faults", "summary", fleet_id=fleet_id)
    except lifecycle_cache.ViewUnavailable as exc:
        return _health_unavailable(claims, fleet_id, exc)
    allowed, _ = _auth.authorize_fleet_scope(claims, fleet_id)
    if not allowed:
        return _err(403, "Not authorized for the requested fleet scope")
    gt = os.environ.get("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE)
    fleets = [fleet_id] if fleet_id is not None else sorted(
        {r["fleetId"] for r in view.get("items") or [] if isinstance(r, dict) and r.get("fleetId")}
    )
    open_rows: list[dict[str, Any]] = []
    for fid in fleets:
        open_rows += groundings.open_groundings_for_fleet(_table, gt, fid)
    return health_source.get_faults_summary(
        claims, fleet_id, view, open_rows, severity=qs.get("severity"), coverage=coverage,
    )


def _handle_vehicle_faults_get(vin: str, qs: dict[str, str], claims: dict[str, Any]) -> dict[str, Any]:
    """GET /vehicles/{vin}/faults (§ 1.3). The fleet comes from the CMS registry, as on
    Stage C's VIN routes, never from the cache or the caller."""
    vin = (vin or "").strip()
    if not vin:
        return _err(400, "vin must not be blank")
    if not _POST_VIN_RE.match(vin):
        return _err(400, "Invalid vin")
    fleet_qs = qs.get("fleetId")
    fleet_qs_norm = (fleet_qs.strip() or None) if fleet_qs is not None else None
    if fleet_qs is not None and fleet_qs_norm is None:
        return _err(400, "fleetId must not be blank")  # before any read: no VIN oracle
    vt = os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE)
    row, err = groundings.resolve_vehicle({"vin": vin}, _table, vt)
    if err is not None:
        return _err(403, "Not authorized for the requested fleet scope")
    fleet_id = str(row["fleetId"])
    if fleet_qs is not None and fleet_qs_norm != fleet_id:
        return _err(403, "Not authorized for the requested fleet scope")
    allowed, _ = _auth.authorize_fleet_scope(claims, fleet_id)
    if not allowed:
        return _err(403, "Not authorized for the requested fleet scope")
    try:
        view, _cov = _health_views("faults", "faults", shard=health_refresh.vin_shard(vin))
    except lifecycle_cache.ViewUnavailable as exc:
        return _health_unavailable(claims, fleet_id, exc)
    resp = health_source.get_vehicle_faults(claims, fleet_id, vin, view)
    resp["headers"] = _CORS
    return resp


def _handle_health_findings_get(qs: dict[str, str], claims: dict[str, Any]) -> dict[str, Any]:
    """GET /health-findings (§ 3.1): Agent 2's findings in the caller's fleets."""
    fleet_id = _fleet_scope(qs)
    try:
        view, _cov = _health_views("findings", "findings", fleet_id=fleet_id)
    except lifecycle_cache.ViewUnavailable as exc:
        return _health_unavailable(claims, fleet_id, exc)
    return health_source.get_health_findings(
        claims, fleet_id, view, severity=qs.get("severity"), kind=qs.get("kind"),
        page_token=qs.get("pageToken"), limit=qs.get("limit"),
    )


def _handle_pm_compliance(qs: dict[str, str], claims: dict[str, Any]) -> dict[str, Any]:
    """GET /pm/compliance (§ 2.1): ADP `pm_vehicle_status` through the health cache (spec D6).

    No fleetId (or `__all__`) is portal-wide for a cross-fleet caller; `_authorize_or_403`
    has already refused a scoped caller asking for that.
    """
    fleet_id = _fleet_scope(qs)
    try:
        view, coverage = _health_views("pm", "pm", fleet_id=fleet_id)
    except lifecycle_cache.ViewUnavailable as exc:
        return _health_unavailable(claims, fleet_id, exc)
    return health_source.get_pm_compliance(
        claims, fleet_id, view, task_code=qs.get("taskCode"), status=qs.get("status"),
        page_token=qs.get("pageToken"), limit=qs.get("limit"), coverage=coverage,
    )


def _handle_pm_schedules_get(qs: dict[str, str], claims: dict[str, Any]) -> dict[str, Any]:
    """GET /pm/schedules: the same per-vehicle rows as /pm/compliance (G7-D6). The old
    `pm-schedules` table is no longer read; plans live in `pm-plans` (/pm/plans)."""
    return _handle_pm_compliance(qs, claims)


_PM_SCHEDULES_GONE = "Replaced by /api/v1/fleet-intelligence/pm/plans"


def _is_retired_pm_write(method: str, resource: str) -> bool:
    """POST /pm/schedules and POST /pm/schedules/{id}/complete (G7-D6): answered 410 before
    any table read, so nothing reaches `pm-schedules` after the migration (task 7.8)."""
    return method == "POST" and (
        resource == "/api/v1/fleet-intelligence/pm/schedules"
        or resource == "/api/v1/fleet-intelligence/pm/schedules/{id}/complete"
    )


# PM plans (fleet-health-api.md § 2.2-2.5; spec D6; group7-notes G7-D4/D5).
_PM_PLANS_TABLE = os.environ.get("PM_PLANS_TABLE_NAME", "")


def _pm_plans_table() -> Any:
    name = os.environ.get("PM_PLANS_TABLE_NAME", _PM_PLANS_TABLE)
    if not name:
        raise RuntimeError("PM_PLANS_TABLE_NAME is not configured")
    return _table(name)


def _pm_vehicle_resolver(vehicle_id: str) -> dict[str, Any] | None:
    """The CMS registry row for ``vehicle_id`` (fleetId, vin), or None."""
    vt = os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE)
    row, err = groundings.resolve_vehicle({"vehicleId": vehicle_id}, _table, vt)
    return None if err is not None else row


def _handle_pm_plans(method: str, qs: dict[str, str], body: Any, claims: dict[str, Any]) -> dict[str, Any]:
    if method == "GET":
        raw = qs.get("fleetId")
        fleet_id = raw.strip() if isinstance(raw, str) and raw.strip() and raw.strip() != _ALL_FLEETS_SENTINEL else None
        vehicle_id = qs.get("vehicleId")
        return pm_plans.list_plans(claims, fleet_id, _pm_plans_table(), vehicle_id=vehicle_id)
    return pm_plans.create_plan(claims, body, _pm_plans_table(), resolve_vehicle=_pm_vehicle_resolver)


def _handle_pm_plan_update(plan_id: str, qs: dict[str, str], body: Any, claims: dict[str, Any]) -> dict[str, Any]:
    raw = qs.get("fleetId")
    fleet_id = raw.strip() if isinstance(raw, str) and raw.strip() and raw.strip() != _ALL_FLEETS_SENTINEL else None
    return pm_plans.update_plan(claims, plan_id, fleet_id, body, _pm_plans_table(),
                                resolve_vehicle=_pm_vehicle_resolver)


def _handle_pm_plan_complete(plan_id: str, body: Any, claims: dict[str, Any]) -> dict[str, Any]:
    return pm_plans.record_completion(claims, plan_id, body, _pm_plans_table(),
                                      resolve_vehicle=_pm_vehicle_resolver)


# --------------------------------------------------------------------------- #
# Cost-actions handler (task 6.2)                                             #
# --------------------------------------------------------------------------- #

_COST_ACTION_VALUES = frozenset({
    "shift_to_depot_off_peak",
    "schedule_inspection",
    "reassign_or_remarket",
    "driver_coaching",
})
_COST_CAUSE_VALUES = frozenset({
    "charging_rate",
    "charging_mix",
    "repeat_repair",
    "low_utilisation",
    "efficiency",
    "unclear",
})
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

# Every cost-action record carries this constant as its ``record_kind``
# attribute so the cross-fleet GET can query the GSI without a table Scan.
_RECORD_KIND = "cost_action"

# call 28: vehicle_vin shape — same pattern as adp_source._VIN_RE.
_POST_VIN_RE = re.compile(r"^[A-Za-z0-9]{1,32}$")

# call 28: finding_id — at most 128 printable non-whitespace ASCII characters.
_FINDING_ID_RE = re.compile(r"^[!-~]{1,128}$")


def _resolve_vehicle_for_cost_action(
    ddb_client: Any,
    vehicles_table: str,
    vehicle_vin: str,
) -> "tuple[str, str] | None":
    """Resolve vehicle_vin → (vehicle_id, fleet_id) via vin-index Query + GetItem.

    W2 (security fix): replaces the full-table Scan on the POST /cost-actions
    hot path.  Two reads per POST instead of one O(N) scan.

    Returns None when the VIN is unknown (0 results) or ambiguous (≥2 VINs in
    the index — fail closed).  Returns (vehicle_id, fleet_id) when found; fleet_id
    may be "" if the vehicle row has no fleetId set.
    """
    kwargs: dict[str, Any] = {
        "TableName": vehicles_table,
        "IndexName": "vin-index",
        "KeyConditionExpression": "vin = :v",
        "ExpressionAttributeValues": {":v": {"S": vehicle_vin}},
    }
    hits: list[dict[str, Any]] = []
    while True:
        resp = ddb_client.query(**kwargs)
        hits.extend(resp.get("Items", []))
        if len(hits) > 1:
            # More than one vehicle with this VIN — ambiguous; fail closed.
            return None
        lk = resp.get("LastEvaluatedKey")
        if not lk:
            break
        kwargs["ExclusiveStartKey"] = lk
    if len(hits) != 1:
        return None  # VIN not enrolled
    vehicle_id = hits[0].get("vehicleId", {}).get("S", "")
    if not vehicle_id:
        return None
    get_resp = ddb_client.get_item(
        TableName=vehicles_table,
        Key={"vehicleId": {"S": vehicle_id}},
        ProjectionExpression="fleetId",
    )
    vehicle_item = get_resp.get("Item")
    if vehicle_item is None:
        return None
    fleet_id = vehicle_item.get("fleetId", {}).get("S", "")
    return (vehicle_id, fleet_id)


def _resolve_vehicle_for_get(
    ddb_client: Any,
    vehicles_table: str,
    vehicle_id: str,
) -> "str | None":
    """Look up fleet_id by vehicleId using a GetItem.

    W2 (security fix): replaces the full-table Scan on GET /cost-actions?vehicleId=.

    Returns the fleet_id string (may be "" when the vehicle row has no fleetId),
    or None when vehicleId is not in the vehicles table.
    """
    resp = ddb_client.get_item(
        TableName=vehicles_table,
        Key={"vehicleId": {"S": vehicle_id}},
        ProjectionExpression="fleetId",
    )
    item = resp.get("Item")
    if item is None:
        return None
    return item.get("fleetId", {}).get("S", "")


def _handle_cost_actions(body: dict[str, Any], claims: dict[str, Any]) -> dict[str, Any]:
    """POST /cost-actions handler (G6-D5).

    Handler order (G6-D5, updated for W1/W2/call-28 security fixes):
      1. Body validation → 400
      2. Token sub present and non-empty → 403
      3. Resolve vehicle_vin via vin-index Query + GetItem (W2); no fleet or
         empty fleetId → 403
      4. authorize_fleet_write(claims, fleet_id) → 403
      5. Conditional put; ConditionalCheckFailedException → fleet check on
         stored record (W1), then read-back body compare
    """
    from botocore.exceptions import ClientError  # noqa: PLC0415

    # 1. Body validation.
    _REQUIRED = ("cost_action", "vehicle_vin", "month", "cause", "finding_id")
    for field in _REQUIRED:
        if field not in body or body[field] is None:
            return _err(400, f"Missing required field: {field!r}")

    cost_action = str(body["cost_action"])
    vehicle_vin = str(body["vehicle_vin"])
    month = str(body["month"])
    cause = str(body["cause"])
    finding_id = str(body["finding_id"])

    if cost_action not in _COST_ACTION_VALUES:
        return _err(400, f"Invalid cost_action: {cost_action!r}")
    if cause not in _COST_CAUSE_VALUES:
        return _err(400, f"Invalid cause: {cause!r}")
    if not _MONTH_RE.match(month):
        return _err(400, f"Invalid month format: {month!r}; expected YYYY-MM")
    # call 28: vehicle_vin shape check (A-Za-z0-9, 1–32 chars).
    if not _POST_VIN_RE.match(vehicle_vin):
        return _err(400, "vehicle_vin contains invalid characters or exceeds 32 characters")
    # call 28: finding_id must be 1–128 printable non-whitespace ASCII chars.
    if not _FINDING_ID_RE.match(finding_id):
        return _err(400, "finding_id must be 1–128 printable non-whitespace characters")

    # 2. Verify token sub.  Body fields 'approver' / 'approver_sub' are discarded.
    approver_sub = str(claims.get("sub") or "").strip()
    if not approver_sub:
        return _err(403, "Not authorized for the requested fleet scope")

    # 3. Resolve VIN → (vehicle_id, fleet_id) via vin-index Query + GetItem (W2).
    #    Replaces the full-table Scan that was on the hot path.
    import boto3  # noqa: PLC0415
    vehicles_table = os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE)
    ddb_client = boto3.client("dynamodb")
    entry = _resolve_vehicle_for_cost_action(ddb_client, vehicles_table, vehicle_vin)
    if entry is None:
        return _err(403, "Not authorized for the requested fleet scope")
    vehicle_id, fleet_id = entry
    if not fleet_id:
        return _err(403, "Not authorized for the requested fleet scope")

    # 4. Write-standing + fleet membership check.
    allowed, _reason = _auth.authorize_fleet_write(claims, fleet_id)
    if not allowed:
        return _err(403, "Not authorized for the requested fleet scope")

    # 5. Conditional put (idempotent on finding_id).
    record_id = "ca-" + hashlib.sha256(finding_id.encode()).hexdigest()
    created_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    item: dict[str, Any] = {
        "record_id": record_id,
        "record_kind": _RECORD_KIND,  # W3: enables record_kind-created_at-index GSI
        "vin": vehicle_vin,
        "vehicle_id": vehicle_id,
        "fleet_id": fleet_id,
        "action": cost_action,
        "month": month,
        "cause": cause,
        "approver_sub": approver_sub,
        "finding_id": finding_id,
        "created_at": created_at,
    }
    table = _table(_COST_ACTIONS_TABLE)
    try:
        table.put_item(
            Item=_to_ddb(item),
            ConditionExpression="attribute_not_exists(record_id)",
        )
        return _ok({"record_id": record_id})
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
    # ConditionalCheckFailed → read-back with ConsistentRead.
    read_resp = table.get_item(Key={"record_id": record_id}, ConsistentRead=True)
    stored = read_resp.get("Item")
    if stored is None:
        # Race: item disappeared between the CCF and the read-back.  Treat as
        # a transient conflict — caller should retry (D5: 5xx is retryable,
        # 409 would be treated as a permanent decline by CmsExecutor).
        return _err(503, "Cost action record lost between write check and read-back")
    # W1: before comparing body fields, verify the stored record belongs to the
    # caller's authorized fleet.  A cross-fleet finding_id guess (attacker submits
    # their own VIN with a guessed finding_id belonging to another fleet) must
    # produce the same generic 403 as a fleet-check failure, not the discriminating
    # 409 that would confirm existence of the other fleet's finding.
    stored_native = _to_native(stored) if stored else {}
    if stored_native.get("fleet_id") != fleet_id:
        return _err(403, "Not authorized for the requested fleet scope")
    # Compare the immutable identity fields using the original VIN string.
    body_matches = (
        stored_native.get("action") == cost_action
        and stored_native.get("vin") == vehicle_vin
        and stored_native.get("month") == month
        and stored_native.get("cause") == cause
    )
    if body_matches:
        stored_record_id = str(stored_native.get("record_id", record_id))
        return _ok({"record_id": stored_record_id})
    return _err(409, "Cost action already recorded with a different body")


def _handle_cost_actions_get(
    qs: dict[str, str], claims: dict[str, Any],
) -> dict[str, Any]:
    """GET /cost-actions — list recorded cost actions (G6-D5).

    Query params: fleetId (optional), vehicleId (optional, additional filter).
    Returns at most 200 items, newest first.  ``truncated: true`` when the cap
    was hit.  Never returns approver_sub, vin or any sub.
    decidedByYou: True when the caller's sub matches the record's approver_sub.

    Call 10 (vehicle tab scope): when vehicleId is given without fleetId,
    resolve the vehicle's fleet and enforce read scope on it.

    W2/W3 (security fixes): vehicleId resolution uses GetItem (not a full-table
    scan); both per-fleet and cross-fleet reads use bounded GSI queries (not a
    table Scan).

    V1 (Fix G6-V1, security review cycle 2 Suggestion fix): GET ?vehicleId=
    queries ``vehicle_id-created_at-index`` newest-first, filtering each page
    by ``fleet_id == vehicle_fleet`` (defence against a stored record carrying
    this vehicle_id but another fleet — the N10e ghost fixture is the
    archetype) and paging until _CAP+1 matching items or the index is
    exhausted.  Pre-fix the handler read the fleet's newest 201 records and
    Python-filtered by vehicle_id; when those 201 were all for other
    vehicles, the target vehicle's older records vanished with ``truncated``
    unset.
    """
    import boto3  # noqa: PLC0415

    fleet_id = _fleet_scope(qs)
    vehicle_id_filter = (qs.get("vehicleId") or "").strip() or None
    caller_sub = str(claims.get("sub") or "").strip()

    _CAP = 200

    # Vehicle-tab scope (call 10): vehicleId → resolve fleet via GetItem (W2),
    # enforce read scope, and verify consistency when both params are supplied.
    vehicle_fleet: str | None = None
    if vehicle_id_filter is not None:
        vehicles_table = os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE)
        ddb_client = boto3.client("dynamodb")
        fleet_str = _resolve_vehicle_for_get(ddb_client, vehicles_table, vehicle_id_filter)
        # None → vehicleId not in vehicles table; "" → no fleetId set.
        vehicle_fleet = fleet_str if (fleet_str is not None and fleet_str) else None
        if vehicle_fleet is None:
            # Unknown vehicle or vehicle with no fleet → 403 (not a probe oracle).
            return _err(403, "Not authorized for the requested fleet scope")
        allowed, _reason = _auth.authorize_fleet_scope(claims, vehicle_fleet)
        if not allowed:
            return _err(403, "Not authorized for the requested fleet scope")
        if fleet_id is not None and fleet_id != vehicle_fleet:
            # Both fleetId and vehicleId given but vehicle's fleet != fleetId.
            return _err(403, "Not authorized for the requested fleet scope")
        # Use the resolved fleet for the query.
        fleet_id = vehicle_fleet

    table = _table(_COST_ACTIONS_TABLE)
    raw_items: list[Any] = []

    if vehicle_id_filter is not None:
        # V1: query vehicle_id-created_at-index newest-first, filter each page
        # by fleet_id == vehicle_fleet (defence against a stored record
        # carrying this vehicle_id but another fleet — the N10e ghost
        # fixture is the archetype).  Page until _CAP+1 matching items or
        # the index is exhausted, so ``truncated`` reflects whether more
        # matching records exist beyond the cap — not whether the raw page
        # happens to be dominated by non-matching rows.
        remaining = _CAP + 1
        exclusive_start_key: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "IndexName": "vehicle_id-created_at-index",
                "KeyConditionExpression": "vehicle_id = :vid",
                "ExpressionAttributeValues": {":vid": vehicle_id_filter},
                "ScanIndexForward": False,
                "Limit": remaining - len(raw_items),
            }
            if exclusive_start_key is not None:
                kwargs["ExclusiveStartKey"] = exclusive_start_key
            resp = table.query(**kwargs)
            for item in resp.get("Items", []):
                if item.get("fleet_id") == vehicle_fleet:
                    raw_items.append(item)
                    if len(raw_items) >= remaining:
                        break
            if len(raw_items) >= remaining:
                break
            exclusive_start_key = resp.get("LastEvaluatedKey")
            if not exclusive_start_key:
                break
    elif fleet_id is not None:
        # Per-fleet: query fleet_id-created_at-index newest-first with a hard bound
        # of _CAP+1 items.  Stop as soon as we have _CAP+1 so we can set truncated.
        remaining = _CAP + 1
        resp = table.query(
            IndexName="fleet_id-created_at-index",
            KeyConditionExpression="fleet_id = :fid",
            ExpressionAttributeValues={":fid": fleet_id},
            ScanIndexForward=False,
            Limit=remaining,
        )
        raw_items.extend(resp.get("Items", []))
        while resp.get("LastEvaluatedKey") and len(raw_items) < remaining:
            resp = table.query(
                IndexName="fleet_id-created_at-index",
                KeyConditionExpression="fleet_id = :fid",
                ExpressionAttributeValues={":fid": fleet_id},
                ExclusiveStartKey=resp["LastEvaluatedKey"],
                ScanIndexForward=False,
                Limit=remaining - len(raw_items),
            )
            raw_items.extend(resp.get("Items", []))
    else:
        # Cross-fleet caller: query record_kind-created_at-index instead of
        # a full-table Scan (W3).  record_kind = "cost_action" on every record.
        remaining = _CAP + 1
        resp = table.query(
            IndexName="record_kind-created_at-index",
            KeyConditionExpression="record_kind = :rk",
            ExpressionAttributeValues={":rk": _RECORD_KIND},
            ScanIndexForward=False,
            Limit=remaining,
        )
        raw_items.extend(resp.get("Items", []))
        while resp.get("LastEvaluatedKey") and len(raw_items) < remaining:
            resp = table.query(
                IndexName="record_kind-created_at-index",
                KeyConditionExpression="record_kind = :rk",
                ExpressionAttributeValues={":rk": _RECORD_KIND},
                ExclusiveStartKey=resp["LastEvaluatedKey"],
                ScanIndexForward=False,
                Limit=remaining - len(raw_items),
            )
            raw_items.extend(resp.get("Items", []))

    # Normalise, filter, sort newest-first, cap at 200.
    items = [_to_native(item) for item in raw_items]
    if vehicle_id_filter:
        items = [it for it in items if it.get("vehicle_id") == vehicle_id_filter]
    items.sort(key=lambda it: it.get("created_at", ""), reverse=True)
    truncated = len(items) > _CAP
    items = items[:_CAP]

    data = []
    for it in items:
        row: dict[str, Any] = {
            "recordId": it.get("record_id"),
            "vehicleId": it.get("vehicle_id"),
            "fleetId": it.get("fleet_id"),
            "action": it.get("action"),
            "month": it.get("month"),
            "cause": it.get("cause"),
            "findingId": it.get("finding_id"),
            "createdAt": it.get("created_at"),
            "decidedByYou": bool(caller_sub and it.get("approver_sub") == caller_sub),
        }
        # Never include approver_sub, vin, or sub in the response body.
        data.append(row)

    result: dict[str, Any] = {"data": data}
    if truncated:
        result["truncated"] = True
    return _ok(result)


# --------------------------------------------------------------------------- #
# Authorization gate for /api/v1/fleet-intelligence/* routes
#
# Pre-fix: every route scoped by a caller-supplied `fleetId` (or, for pm/
# complete, by scheduleId) with no check that the caller was authorized for
# that scope — a signed-in fleet-operator could read any fleet, and any
# authenticated caller could mark any schedule complete. See
# issues/2026-09-25-fleet-intelligence-routes-trust-caller-fleet-id/.
#
# The check reuses `_auth.authorize_fleet_scope` (mirrors the pattern in
# services/connectors/oem1/_lib/fleet_membership.py + the group parser every
# OEM1 admin handler wraps around it) — see _auth.py for the rationale of
# each group's tier.
# --------------------------------------------------------------------------- #
def _authorize_or_403(
    event: dict[str, Any],
    method: str,
    resource: str,
    params: dict[str, Any],
    qs: dict[str, str],
    body: dict[str, Any],
) -> dict[str, Any] | None:
    """Return a 403 response if the caller isn't authorized for this request's
    fleet scope; None if authorized.

    Route → fleet-scope resolution:
      - POST /pm/schedules and POST /pm/schedules/{id}/complete are retired
        (410 in `handler` before this runs; G7-D6).
      - POST /pm/plans and POST /pm/plans/{planId}/complete → body.fleetId
        (write rule); the handler re-checks the stored plan's fleet.
      - everything else → qs.fleetId, normalised through the existing
        `_fleet_scope` so `__all__` and blank stay portal-wide.
    """
    claims = _auth.claims_from_event(event)

    # Writes need write standing, not the read rule (issues/2026-10-05-fi-pm-
    # schedule-write-admits-read-only-roles): `authorize_fleet_scope` admits every
    # cross-fleet group, so the read-only fleet-viewer could create and complete PM
    # schedules on any fleet. A read-only caller is refused before the schedule
    # lookup, so it can't probe which schedules exist either.
    is_write = method in ("POST", "PUT", "PATCH", "DELETE")
    if is_write and not _auth.has_write_standing(claims):
        return _err(403, "Not authorized for the requested fleet scope")

    if method == "POST" and resource in (
        "/api/v1/fleet-intelligence/pm/plans",
        "/api/v1/fleet-intelligence/pm/plans/{planId}/complete",
    ):
        # PM plan create and completion carry the fleet in the BODY (G7-D5). A missing
        # fleetId resolves to None, which only platform-admin passes, so it reaches the
        # handler's own 400; the handler re-checks the stored plan's fleet.
        raw = body.get("fleetId") if isinstance(body, dict) else None
        fleet_id = raw.strip() if isinstance(raw, str) else None
        if not fleet_id or fleet_id == _ALL_FLEETS_SENTINEL:
            fleet_id = None
    elif method == "POST" and resource.endswith("/cost-actions"):
        # G6-D5: the vehicle's fleet is not in the query string; the generic
        # path would refuse every fleet-operator (authorize_fleet_write with
        # fleet_id=None only allows platform-admin).  Return None here so
        # _handle_cost_actions performs the vehicle-resolving fleet check.
        return None
    elif method == "POST" and (
        resource == "/api/v1/fleet-intelligence/groundings"
        or resource.endswith("/return-to-service")
        or resource == "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service-override"
        or resource == "/api/v1/fleet-intelligence/groundings/{vehicleId}/override-bookings"
    ):
        # G6-7/G6-9: vehicle's fleet resolved from registry inside the handler.
        # Defer — the handler checks write standing and fleet membership.
        # Spec D8 (Group 9): the override route resolves the fleet the same way.
        # Spec D9b: the retry route resolves the fleet the same way.
        return None
    elif method == "POST" and resource == "/api/v1/fleet-intelligence/moves":
        # G7E-D5: the fleet is in the AVX Action's parameters (server-set), not in the
        # query string.  Write standing is already checked above; fleet membership is
        # checked inside moves.create_move after reading the Action.  Defer here.
        return None
    elif method == "GET" and resource.endswith("/cost-actions") and qs.get("vehicleId") is not None:
        # Call 15: normalise vehicleId once; a blank-but-present param is a 400.
        # Deferral only when vehicleId is non-blank and fleetId is absent.
        # When both are supplied, run the generic fleet check here and let the
        # handler verify the vehicle's fleet matches fleetId.
        vid_norm = (qs.get("vehicleId") or "").strip() or None
        if qs.get("vehicleId") is not None and vid_norm is None:
            # Present but blank (e.g. vehicleId=%20) — bad request, not auth.
            return _err(400, "vehicleId must not be blank")
        if vid_norm is not None and _fleet_scope(qs) is None:
            # vehicleId without fleetId — handler resolves the fleet and checks scope.
            return None
        # Both vehicleId (non-blank) and fleetId present: run the generic fleet
        # check for fleetId, then defer to the handler for the vehicle-fleet check.
        fleet_id = _fleet_scope(qs)
    elif method == "GET" and "/vehicles/" in resource and (
        resource.endswith("/recalls") or resource.endswith("/coverage")
        or resource == "/api/v1/fleet-intelligence/vehicles/{vin}/faults"
    ):
        # G6-5: VIN recall/coverage routes — fleet resolved from registry inside handler
        return None
    else:
        fleet_id = _fleet_scope(qs)

    if is_write:
        allowed, _reason = _auth.authorize_fleet_write(claims, fleet_id)
    else:
        allowed, _reason = _auth.authorize_fleet_scope(claims, fleet_id)
    if allowed:
        return None
    # Deliberately generic message — must NOT echo the requested fleetId
    # (would confirm-or-deny cross-tenant fleet existence to a probing
    # caller) and must NOT echo the reason (would leak group membership).
    return _err(403, "Not authorized for the requested fleet scope")


# --------------------------------------------------------------------------- #
# Groundings handlers (G6-7, G6-9)
# --------------------------------------------------------------------------- #

def _handle_groundings_create(body: dict[str, Any], claims: dict[str, Any]) -> dict[str, Any]:
    """POST /api/v1/fleet-intelligence/groundings (G6-7)."""
    # 1. sub check
    approver_sub = str(claims.get("sub") or "").strip()
    if not approver_sub:
        return _err(403, "Not authorized for the requested fleet scope")

    # 2. body validation — G6-18: non-dict body → 400; non-string fields → 400
    if not isinstance(body, dict):
        return _err(400, "Request body must be a JSON object")
    # Stage D (spec D9, group7-notes G7-D7): the fault form carries `faultCodes` instead of
    # `campaignId` ({vin, faultCodes, findingId, actionId}, AVX CmsExecutor). Exactly one.
    has_faults = body.get("faultCodes") is not None
    if has_faults and body.get("campaignId") is not None:
        return _err(400, "Exactly one of campaignId or faultCodes is allowed")
    fields = ("vin", "findingId", "actionId") if has_faults else ("vin", "campaignId", "findingId", "actionId")
    for field in fields:
        val = body.get(field)
        if not isinstance(val, str) or not val.strip():
            return _err(400, f"Missing required field: {field!r}")
    fault_codes = None
    campaign_id = ""
    if has_faults:
        fault_codes = groundings.validate_fault_codes(body.get("faultCodes"))
        if fault_codes is None:
            return _err(400, "faultCodes must be 1-10 unique fault codes")
    else:
        campaign_id = body["campaignId"].strip()
        if not groundings._CAMPAIGN_ID_RE.match(campaign_id):
            return _err(400, f"Invalid campaignId: {campaign_id!r}")
    finding_id = body["findingId"].strip()
    action_id = body["actionId"].strip()
    if not groundings._PRINTABLE_RE.match(finding_id):
        return _err(400, "findingId must be 1–128 printable non-whitespace characters")
    if not groundings._PRINTABLE_RE.match(action_id):
        return _err(400, "actionId must be 1–128 printable non-whitespace characters")
    # G6-22 (review cycle 3): body vin uses the VIN routes' pattern, checked before any
    # registry read (an oversize key is a DynamoDB ValidationException, i.e. a 500).
    if not _POST_VIN_RE.match(body["vin"].strip()):
        return _err(400, "Invalid vin")

    # G6-22: optional vehicleId in body must be a string within _PRINTABLE_RE.
    _vid_body = body.get("vehicleId")
    if _vid_body is not None:
        if not isinstance(_vid_body, str):
            return _err(400, "vehicleId must be a string")
        if not groundings._PRINTABLE_RE.match(_vid_body):
            return _err(400, "vehicleId must be 1–128 printable non-whitespace characters")

    # 3. resolve vehicle from registry — G6-18: generic 403 for all resolution failures
    vehicles_table = os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE)
    row, err = groundings.resolve_vehicle(body, _table, vehicles_table)
    if err is not None:
        # Replace any 400 (e.g. "VIN matches multiple vehicles") with generic 403 so
        # no registry facts are revealed before the fleet check (G6-18).
        err_status = (err or {}).get("statusCode", 403)
        if err_status != 403:
            err = _err(403, "Not authorized for the requested fleet scope")
        err["headers"] = _CORS
        return err

    vehicle_id = str(row["vehicleId"])
    vin = str(row["vin"])
    fleet_id = str(row["fleetId"])

    # 4. write standing on registry fleet
    allowed, _reason = _auth.authorize_fleet_write(claims, fleet_id)
    if not allowed:
        return _err(403, "Not authorized for the requested fleet scope")

    # 5. conditional put
    gt = os.environ.get("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE)
    if fault_codes is not None:
        resp = groundings.create_fault_grounding(
            _table, gt, vehicle_id, action_id, vin, fleet_id,
            fault_codes, finding_id, approver_sub,
        )
    else:
        resp = groundings.create_grounding(
            _table, gt, vehicle_id, action_id, vin, fleet_id,
            campaign_id, finding_id, approver_sub,
        )
    resp["headers"] = _CORS
    return resp


def return_to_service_core(
    row: dict,
    returner_sub: str,
    returner_kind: str,
    *,
    table_fn: Any,
    groundings_table: str,
    recall_cache_fn: Any,
    health_view_fn: Any,
    clock_fn: "Any | None" = None,
    rows_ok_fn: "Any | None" = None,
) -> dict:
    """Core return-to-service logic for reuse by automated callers (spec D5 sim_operator).

    Returns {statusCode, body} — same shape as groundings.return_to_service.

    ``rows_ok_fn`` is forwarded to ``groundings.return_to_service``; the stand-in passes
    ``sim_operator._rows_ok_for_fleet(fleet_id)`` so the gate refuses a vehicle whose base-table
    rows include a non-FI-fault row or a row under another fleet.  The HTTP route passes nothing.
    """
    vehicle_id = str(row.get("vehicleId") or "")
    vin = str(row.get("vin") or "")
    fleet_id = str(row.get("fleetId") or "")

    recall = recall_cache_fn(vin)
    # The view the fault check accepted is the one the evidence is read from (one read per
    # call), so returnEvidence is the gate's own answer, not a second look at the cache.
    accepted: dict[str, Any] = {}

    def _fault_check(codes: list) -> tuple:
        try:
            view = health_view_fn(vin)
        except lifecycle_cache.ViewUnavailable:
            return health_source.RTS_HEALTH_CACHE_UNAVAILABLE, list(codes)
        accepted["view"] = view
        return health_source.fault_repair_blockers(vin, codes, view)

    def _evidence(codes: list) -> "dict | None":
        if "view" not in accepted:
            return None
        return health_source.fault_repair_accepted_refs(vin, codes, accepted["view"])

    return groundings.return_to_service(
        table_fn, groundings_table, vehicle_id, vin, fleet_id,
        returner_sub, recall, recall_source.blocking_recalls,
        clock_fn=clock_fn or (lambda: _utcnow().isoformat()),
        fault_check_fn=_fault_check,
        returner_kind=returner_kind,
        return_evidence=_evidence,
        rows_ok_fn=rows_ok_fn,
    )


def _handle_groundings_rts(
    vehicle_id: str, body: dict[str, Any], claims: dict[str, Any]
) -> dict[str, Any]:
    """POST /groundings/{vehicleId}/return-to-service (G6-9)."""
    # 1. sub check
    returner_sub = str(claims.get("sub") or "").strip()
    if not returner_sub:
        return _err(403, "Not authorized for the requested fleet scope")

    # G6-18: normalise vehicleId once — strip and bound it here, use registry row later
    vehicle_id = (vehicle_id or "").strip()
    if not vehicle_id:
        return _err(400, "vehicleId required in path")
    if not groundings._PRINTABLE_RE.match(vehicle_id):
        return _err(400, "vehicleId must be 1–128 printable non-whitespace characters")

    # 2. resolve vehicle from registry (call 16: use registry VIN, not body)
    vehicles_table = os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE)
    row, err = groundings.resolve_vehicle({"vehicleId": vehicle_id}, _table, vehicles_table)
    if err is not None:
        err["headers"] = _CORS
        return err

    fleet_id = str(row["fleetId"])
    vin = str(row["vin"])
    # G6-18: use the registry's vehicleId (already stripped/canonical), not the raw path param
    registry_vid = str(row["vehicleId"])

    # 3. write standing on registry fleet
    allowed, _reason = _auth.authorize_fleet_write(claims, fleet_id)
    if not allowed:
        return _err(403, "Not authorized for the requested fleet scope")

    # 4-5. recall cache, fault check against the health view, close or 409: the same core
    # the simulated fleet operator calls (spec 2026-11-02-fi-ground-book-return D5).
    resp = return_to_service_core(
        {"vehicleId": registry_vid, "vin": vin, "fleetId": fleet_id},
        returner_sub, "operator",
        table_fn=_table,
        groundings_table=os.environ.get("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE),
        recall_cache_fn=lambda v: _load_recall_cache(vin=v),
        health_view_fn=lambda v: _health_views(
            "faults", "faults", shard=health_refresh.vin_shard(v))[0],
    )
    resp["headers"] = _CORS
    return resp



def _bearer_token(headers: dict) -> str:
    """Extract the raw ID token from the Authorization header (no 'Bearer ' prefix).

    Copied from modules/cms_ui/source/handlers/main_api/fi_action_queue.py — not
    imported: the two modules are in separate Lambda bundles with no shared import path.
    https only: the token is forwarded to DMS; forwarding to http would leak it.
    """
    if not isinstance(headers, dict):
        return ""
    raw = next(
        (v for k, v in headers.items() if isinstance(k, str) and k.lower() == "authorization"),
        None,
    )
    if not isinstance(raw, str):
        return ""
    raw = raw.strip()
    if raw[:7].lower() == "bearer ":
        raw = raw[7:].strip()
    return raw or ""


def _handle_groundings_rts_override(
    vehicle_id: str, body: Any, claims: dict[str, Any], token: str = ""
) -> dict[str, Any]:
    """POST /groundings/{vehicleId}/return-to-service-override (AVX spec D8, Group 9).

    A person returns the vehicle without a repair record, with a written reason. The
    returner is the API Gateway-verified claims' ``sub``; the body may carry only ``reason``.
    Every format check runs before any registry read. The gate is
    ``groundings.override_return_to_service`` with ``health_source.override_blockers``.

    D9b: after the rows are closed, ``override_bookings.cancel_unused`` is called with
    the operator's own token, and ``overrideBookings`` is written on each closed row.
    The return is never undone by a DMS failure.
    """
    # 1. sub from the verified claims, never the body
    returner_sub = str(claims.get("sub") or "").strip()
    if not returner_sub:
        return _err(403, "Not authorized for the requested fleet scope")

    # 2. path and body format, before any read
    vehicle_id = (vehicle_id or "").strip()
    if not vehicle_id:
        return _err(400, "vehicleId required in path")
    if not groundings._PRINTABLE_RE.match(vehicle_id):
        return _err(400, "vehicleId must be 1–128 printable non-whitespace characters")
    if not isinstance(body, dict) or set(body) != {"reason"}:
        return _err(400, "Request body must be exactly {\"reason\": <string>}")
    reason = groundings.validate_override_reason(body.get("reason"))
    if reason is None:
        return _err(400, "reason must be 10-500 characters with no control characters")

    # 3. resolve vehicle from the registry
    vehicles_table = os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE)
    row, err = groundings.resolve_vehicle({"vehicleId": vehicle_id}, _table, vehicles_table)
    if err is not None:
        err["headers"] = _CORS
        return err
    fleet_id = str(row["fleetId"])
    vin = str(row["vin"])
    registry_vid = str(row["vehicleId"])

    # 4. write standing on the registry fleet
    allowed, _reason = _auth.authorize_fleet_write(claims, fleet_id)
    if not allowed:
        return _err(403, "Not authorized for the requested fleet scope")

    def _health_check(codes: list) -> tuple:
        try:
            view = _health_views("faults", "faults", shard=health_refresh.vin_shard(vin))[0]
        except lifecycle_cache.ViewUnavailable:
            return health_source.RTS_HEALTH_CACHE_UNAVAILABLE, [], None
        return health_source.override_blockers(vin, codes, view)

    resp = groundings.override_return_to_service(
        _table, os.environ.get("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE),
        registry_vid, vin, fleet_id, returner_sub, reason,
        _load_recall_cache(vin=vin), recall_source.blocking_recalls,
        _health_check,
        clock_fn=lambda: _utcnow().isoformat(),
    )
    if resp.get("statusCode") == 200:
        out = json.loads(resp["body"])
        returned_ids = out.get("returnedActionIds") or []
        returned_at = out.get("returnedAt", "")
        codes = out.get("faultCodes") or []

        # D9b: cancel unused bookings with the operator's own token.
        # Only call DMS for the rows this request closed (returned_ids).  When
        # returned_ids is empty another request closed them concurrently and
        # already passed the same health gate — no need to call DMS again.
        dms_endpoint = os.environ.get("DMS_API_ENDPOINT", "")
        if returned_ids:
            booking_result = override_bookings.cancel_unused(
                vin, codes, reason, token, dms_endpoint, timeout_s=8.0,
            )
        else:
            # Nothing closed here: no DMS call was made, so claim no outcome (review c2 S3).
            booking_result = {"status": "skipped", "cancelled": [], "kept": []}

        # Write overrideBookings on each closed row (condition prevents re-write on another returner)
        checked_at = _utcnow().isoformat()
        stored_bookings = {
            **booking_result,
            "checkedAt": checked_at,
            "cancelledBySub": returner_sub,
        }
        if returned_ids:
            from boto3.dynamodb.conditions import Attr as _Attr  # noqa: PLC0415
            gt = os.environ.get("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE)
            gtable = _table(gt)
            for action_id in returned_ids:
                try:
                    gtable.update_item(
                        Key={"vehicleId": registry_vid, "actionId": action_id},
                        UpdateExpression="SET overrideBookings = :bk",
                        ConditionExpression=(
                            _Attr("returnedByKind").eq(groundings.OVERRIDE_KIND)
                            & _Attr("returnedAt").eq(returned_at)
                        ),
                        ExpressionAttributeValues={":bk": stored_bookings},
                    )
                except Exception as exc:  # noqa: BLE001 — the return stands; say the record didn't
                    _LOG.warning("fi_rts_override: bookings record not written actionId=%s error=%s",
                                 action_id, type(exc).__name__)

        out["bookings"] = booking_result
        resp["body"] = json.dumps(out, default=str)

        n_cancelled = len(booking_result.get("cancelled") or [])
        n_kept = len(booking_result.get("kept") or [])
        _LOG.info(
            "fi_rts_override: returned vehicleId=%s fleetId=%s actionIds=%s codes=%s "
            "returnerSub=%s reasonChars=%d bookingsStatus=%s bookingsCancelled=%d bookingsKept=%d",
            registry_vid, fleet_id, ",".join(returned_ids),
            ",".join(codes), returner_sub, len(reason),
            booking_result.get("status"), n_cancelled, n_kept,
        )
    resp["headers"] = _CORS
    return resp


def _handle_override_bookings(
    vehicle_id: str, body: Any, claims: dict[str, Any], token: str = ""
) -> dict[str, Any]:
    """POST /groundings/{vehicleId}/override-bookings — retry route (spec D9b).

    Re-runs ``cancel_unused`` for override groundings whose bookings are not yet done.
    Refusals (409, no DMS call): ``grounded`` (any open row), ``nothing_to_cancel``
    (no pending override rows), then the override health gate (fault_feed_not_live,
    health_cache_unavailable, current_stop_driving_fault).
    """
    # 1. sub from claims
    caller_sub = str(claims.get("sub") or "").strip()
    if not caller_sub:
        return _err(403, "Not authorized for the requested fleet scope")

    # 2. path and body format
    vehicle_id = (vehicle_id or "").strip()
    if not vehicle_id:
        return _err(400, "vehicleId required in path")
    if not groundings._PRINTABLE_RE.match(vehicle_id):
        return _err(400, "vehicleId must be 1–128 printable non-whitespace characters")
    if not isinstance(body, dict) or body != {}:
        return _err(400, "Request body must be exactly {}")

    # 3. resolve vehicle
    vehicles_table = os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE)
    row, err = groundings.resolve_vehicle({"vehicleId": vehicle_id}, _table, vehicles_table)
    if err is not None:
        err["headers"] = _CORS
        return err
    fleet_id = str(row["fleetId"])
    vin = str(row["vin"])
    registry_vid = str(row["vehicleId"])

    # 4. auth
    allowed, _reason = _auth.authorize_fleet_write(claims, fleet_id)
    if not allowed:
        return _err(403, "Not authorized for the requested fleet scope")

    gt = os.environ.get("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE)

    # 5. 409 grounded if any open grounding row
    open_rows = groundings.open_groundings_for_vehicle(_table, gt, registry_vid)
    if open_rows:
        resp = {
            "statusCode": 409,
            "body": json.dumps({
                "reason": "grounded",
                "message": "Vehicle has open groundings; use return-to-service-override instead.",
                "campaign_ids": [],
            }),
            "headers": _CORS,
        }
        return resp

    # 6. find pending override rows (overrideBookings absent or status != done)
    pending_rows = groundings.returned_override_rows_without_done(
        _table, gt, registry_vid, fleet_id
    )
    if not pending_rows:
        resp = {
            "statusCode": 409,
            "body": json.dumps({
                "reason": "nothing_to_cancel",
                "message": "No returned override groundings with outstanding bookings.",
                "campaign_ids": [],
            }),
            "headers": _CORS,
        }
        return resp

    # 7. health gate (same checks as override route, D9c included)
    codes = sorted({c for r in pending_rows for c in (r.get("faultCodes") or [])})

    try:
        view = _health_views("faults", "faults", shard=health_refresh.vin_shard(vin))[0]
        health_reason, health_codes, _evidence = health_source.override_blockers(vin, codes, view)
    except lifecycle_cache.ViewUnavailable:
        health_reason = health_source.RTS_HEALTH_CACHE_UNAVAILABLE
        health_codes, _evidence = [], None

    if health_reason == "fault_feed_not_live":
        if health_codes:
            msg = (f"No new fault has reached the health data since {health_codes[0]}, "
                   "so the booking can't be cancelled. Try again once the fault feed is current.")
        else:
            msg = ("The health data doesn't show when the fault feed last reported. "
                   "Try again after the next health refresh.")
        resp = {
            "statusCode": 409,
            "body": json.dumps({
                "reason": "fault_feed_not_live", "message": msg,
                "fault_codes": codes, "campaign_ids": [],
            }),
            "headers": _CORS,
        }
        return resp
    if health_reason == "current_stop_driving_fault":
        resp = {
            "statusCode": 409,
            "body": json.dumps({
                "reason": "current_stop_driving_fault",
                "message": (
                    f"This vehicle has a current stop-driving fault "
                    f"({', '.join(health_codes)}), so its service booking can't be cancelled."
                ),
                "fault_codes": list(health_codes), "campaign_ids": [],
            }),
            "headers": _CORS,
        }
        return resp
    if health_reason is not None:
        resp = {
            "statusCode": 409,
            "body": json.dumps({
                "reason": "health_cache_unavailable",
                "message": "Vehicle health data is currently unavailable. Try again shortly.",
                "fault_codes": codes, "campaign_ids": [],
            }),
            "headers": _CORS,
        }
        return resp

    # 8. call cancel_unused with newest row's overrideReason
    newest_row = max(pending_rows, key=lambda r: str(r.get("returnedAt", "")))
    override_reason = str(newest_row.get("overrideReason") or "")
    dms_endpoint = os.environ.get("DMS_API_ENDPOINT", "")
    booking_result = override_bookings.cancel_unused(
        vin, codes, override_reason, token, dms_endpoint, timeout_s=8.0,
    )

    # 9. write overrideBookings on each pending row
    checked_at = _utcnow().isoformat()
    stored_bookings = {
        **booking_result,
        "checkedAt": checked_at,
        "cancelledBySub": caller_sub,
    }
    from boto3.dynamodb.conditions import Attr as _Attr  # noqa: PLC0415
    gtable = _table(gt)
    action_ids: list[str] = []
    for pending_row in pending_rows:
        action_id = str(pending_row["actionId"])
        action_ids.append(action_id)
        returned_at_val = str(pending_row.get("returnedAt", ""))
        try:
            gtable.update_item(
                Key={"vehicleId": registry_vid, "actionId": action_id},
                UpdateExpression="SET overrideBookings = :bk",
                ConditionExpression=(
                    _Attr("returnedByKind").eq(groundings.OVERRIDE_KIND)
                    & _Attr("returnedAt").eq(returned_at_val)
                ),
                ExpressionAttributeValues={":bk": stored_bookings},
            )
        except Exception as exc:  # noqa: BLE001 — the DMS outcome stands; say the record didn't
            _LOG.warning("fi_override_bookings: bookings record not written actionId=%s error=%s",
                         action_id, type(exc).__name__)

    _LOG.info(
        "fi_override_bookings: vehicleId=%s fleetId=%s actionIds=%s codes=%s "
        "callerSub=%s bookingsStatus=%s cancelled=%d kept=%d",
        registry_vid, fleet_id, ",".join(action_ids), ",".join(codes), caller_sub,
        booking_result.get("status"),
        len(booking_result.get("cancelled") or []),
        len(booking_result.get("kept") or []),
    )

    resp = {
        "statusCode": 200,
        "body": json.dumps({"bookings": booking_result, "actionIds": action_ids}, default=str),
        "headers": _CORS,
    }
    return resp


# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #
# Recall and warranty read routes (G6-5, part F)
# --------------------------------------------------------------------------- #

def _handle_recalls_get(qs: dict[str, str]) -> dict[str, Any]:
    """GET /recalls?fleetId= — fleet recall summary."""
    fleet_id = _fleet_scope(qs)
    cache = _recall_slice(lifecycle_cache.KIND_RECALL, fleet_id=fleet_id)
    result = recall_source.get_fleet_summary(fleet_id, cache)
    if not result.get("available"):
        # G6-14: malformed (no reason or non-cohort reason) → 503; not_in_cohort → 200
        if result.get("reason") != "not_in_cohort":
            return _view_unavailable(lifecycle_cache.ViewUnavailable(
                lifecycle_cache.REASON_UNEXPECTED_SHAPE, result.get("lastComputedAt"),
            ))
        return _ok(result)
    gt = os.environ.get("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE)
    if fleet_id is not None:
        open_rows = groundings.open_groundings_for_fleet(_table, gt, fleet_id)
    else:
        fleet_ids = {r.get("fleet_id") for r in (cache.get("cohort") or [])} - {None}
        open_rows = []
        for fid in sorted(fleet_ids):  # sorted for determinism
            open_rows.extend(groundings.open_groundings_for_fleet(_table, gt, fid))
    grounded_by_cid: dict[str, int] = {}
    grounded_vins: set[str] = set()  # distinct vehicles with any open grounding
    for row in open_rows:
        cid = str(row.get("campaignId") or "")
        if cid:
            grounded_by_cid[cid] = grounded_by_cid.get(cid, 0) + 1
        vin = str(row.get("vin") or "")
        if vin:
            grounded_vins.add(vin)
    for c in result.get("campaigns") or []:
        c["grounded"] = grounded_by_cid.get(str(c.get("campaign_id") or ""), 0)
    # Distinct vehicles grounded across all campaigns (a vehicle in two campaigns counts once).
    result["grounded_vehicles"] = len(grounded_vins)
    return _ok(result)


def _handle_campaign_vehicles_get(campaign_id: str, qs: dict[str, str]) -> dict[str, Any]:
    """GET /recalls/{campaignId}/vehicles?fleetId= — per-campaign vehicle list."""
    campaign_id = (campaign_id or "").strip()
    if not campaign_id:
        return _err(400, "campaignId must not be blank")
    if not groundings._CAMPAIGN_ID_RE.match(campaign_id):
        return _err(400, f"Invalid campaignId: {campaign_id!r}")
    fleet_id = _fleet_scope(qs)
    cache = _recall_slice(lifecycle_cache.KIND_RECALL, fleet_id=fleet_id)
    result = recall_source.get_campaign_vehicles(campaign_id, fleet_id, cache)
    if not result.get("available"):
        if result.get("reason") != "not_in_cohort":
            return _view_unavailable(lifecycle_cache.ViewUnavailable(
                lifecycle_cache.REASON_UNEXPECTED_SHAPE, result.get("lastComputedAt"),
            ))
        return _ok(result)
    gt = os.environ.get("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE)
    if fleet_id is not None:
        open_rows = groundings.open_groundings_for_fleet(_table, gt, fleet_id)
    else:
        fleet_ids = {r.get("fleet_id") for r in (cache.get("cohort") or [])} - {None}
        open_rows = []
        for fid in sorted(fleet_ids):
            open_rows.extend(groundings.open_groundings_for_fleet(_table, gt, fid))
    grounded_vins = {
        str(r.get("vin") or "")
        for r in open_rows
        if str(r.get("campaignId") or "") == campaign_id
    }
    for v in result.get("vehicles") or []:
        v["grounded"] = str(v.get("vin") or "") in grounded_vins
    return _ok(result)


def _handle_vehicle_recalls_get(
    vin: str, qs: dict[str, str], claims: dict[str, Any]
) -> dict[str, Any]:
    """GET /vehicles/{vin}/recalls — VIN-level recall list."""
    vin = (vin or "").strip()
    if not vin:
        return _err(400, "vin must not be blank")
    if not _POST_VIN_RE.match(vin):
        return _err(400, "Invalid vin")
    # Security cycle 1 W1: the fleetId format check runs before any registry read, so a
    # blank fleetId answers the same for an enrolled and an unknown VIN (no oracle).
    fleet_qs = qs.get("fleetId")
    fleet_qs_norm = (fleet_qs.strip() or None) if fleet_qs is not None else None
    if fleet_qs is not None and fleet_qs_norm is None:
        return _err(400, "fleetId must not be blank")
    vt = os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE)
    row, err = groundings.resolve_vehicle({"vin": vin}, _table, vt)
    if err is not None:
        # G6-22: remap any non-403 from resolve_vehicle to generic 403 so no
        # registry facts (e.g. "VIN matches multiple vehicles") are revealed.
        if (err or {}).get("statusCode") != 403:
            err = _err(403, "Not authorized for the requested fleet scope")
        err["headers"] = _CORS
        return err
    fleet_id = str(row["fleetId"])
    if fleet_qs is not None and fleet_qs_norm != fleet_id:
        return _err(403, "Not authorized for the requested fleet scope")
    allowed, _ = _auth.authorize_fleet_scope(claims, fleet_id)
    if not allowed:
        return _err(403, "Not authorized for the requested fleet scope")
    # G6-16: load grounding BEFORE recall cache — must appear in every response body
    gt = os.environ.get("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE)
    vid = str(row["vehicleId"])  # G6-15/2700: no `or ""` — resolve_vehicle guarantees present
    open_rows = groundings.open_groundings_for_vehicle(_table, gt, vid)
    grounding = {
        "grounded": bool(open_rows),
        "open": [
            {"action_id": r.get("actionId"), "campaign_id": r.get("campaignId"),
             "finding_id": r.get("findingId"), "grounded_at": r.get("groundedAt"),
             # Stage D (spec D17): a fault grounding names its codes on the vehicle page.
             "reason": "fault" if r.get("reason") == "fault" else "recall",
             "fault_codes": list(r.get("faultCodes") or []) if r.get("reason") == "fault" else []}
            for r in open_rows
        ],
        # Spec D8 (Group 9): returned groundings, newest first (no subs, no names).
        "history": groundings.returned_groundings_for_vehicle(_table, gt, vid),
    }

    def _resp_with_grounding(resp: dict[str, Any]) -> dict[str, Any]:
        body = json.loads(resp["body"])
        body["grounding"] = grounding
        resp["body"] = json.dumps(body)
        return resp

    try:
        cache = _recall_slice(lifecycle_cache.KIND_RECALL, vin=vin)
    except lifecycle_cache.ViewUnavailable as exc:
        # G6-16: 503 still carries grounding
        return _resp_with_grounding(_view_unavailable(exc))

    result = recall_source.get_vehicle_recalls(vin, cache)
    result["grounding"] = grounding  # G6-16: always attach before returning

    if not result.get("available"):
        # G6-14: malformed → 503 with grounding; not_in_cohort → 200 with grounding
        if result.get("reason") != "not_in_cohort":
            return _resp_with_grounding(_view_unavailable(lifecycle_cache.ViewUnavailable(
                lifecycle_cache.REASON_UNEXPECTED_SHAPE, result.get("lastComputedAt"),
            )))
        return _ok(result)

    return _ok(result)


def _handle_vehicle_coverage_get(
    vin: str, qs: dict[str, str], claims: dict[str, Any]
) -> dict[str, Any]:
    """GET /vehicles/{vin}/coverage — VIN-level warranty coverage."""
    vin = (vin or "").strip()
    if not vin:
        return _err(400, "vin must not be blank")
    if not _POST_VIN_RE.match(vin):
        return _err(400, "Invalid vin")
    # Security cycle 1 W1: the fleetId format check runs before any registry read, so a
    # blank fleetId answers the same for an enrolled and an unknown VIN (no oracle).
    fleet_qs = qs.get("fleetId")
    fleet_qs_norm = (fleet_qs.strip() or None) if fleet_qs is not None else None
    if fleet_qs is not None and fleet_qs_norm is None:
        return _err(400, "fleetId must not be blank")
    vt = os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE)
    row, err = groundings.resolve_vehicle({"vin": vin}, _table, vt)
    if err is not None:
        # G6-22: same mapping as /recalls — remap non-403 to generic 403.
        if (err or {}).get("statusCode") != 403:
            err = _err(403, "Not authorized for the requested fleet scope")
        err["headers"] = _CORS
        return err
    fleet_id = str(row["fleetId"])
    if fleet_qs is not None and fleet_qs_norm != fleet_id:
        return _err(403, "Not authorized for the requested fleet scope")
    allowed, _ = _auth.authorize_fleet_scope(claims, fleet_id)
    if not allowed:
        return _err(403, "Not authorized for the requested fleet scope")
    cache = _recall_slice(lifecycle_cache.KIND_WARRANTY, vin=vin)
    result = recall_source.get_vehicle_coverage(vin, cache)
    if not result.get("available"):
        if result.get("reason") != "not_in_cohort":
            return _view_unavailable(lifecycle_cache.ViewUnavailable(
                lifecycle_cache.REASON_UNEXPECTED_SHAPE, result.get("lastComputedAt"),
            ))
    return _ok(result)


def _handle_warranty_summary_get(qs: dict[str, str]) -> dict[str, Any]:
    """GET /warranty/summary?fleetId= — fleet warranty recovery summary."""
    fleet_id = _fleet_scope(qs)
    cache = _recall_slice(lifecycle_cache.KIND_WARRANTY, fleet_id=fleet_id)
    result = recall_source.get_warranty_summary(fleet_id, cache, today=_date.today())
    if not result.get("available"):
        if result.get("reason") != "not_in_cohort":
            return _view_unavailable(lifecycle_cache.ViewUnavailable(
                lifecycle_cache.REASON_UNEXPECTED_SHAPE, result.get("lastComputedAt"),
            ))
    return _ok(result)


def _handle_warranty_claims_get(qs: dict[str, str]) -> dict[str, Any]:
    """GET /warranty/claims?fleetId= — warranty claims and candidates."""
    fleet_id = _fleet_scope(qs)
    cache = _recall_slice(lifecycle_cache.KIND_WARRANTY, fleet_id=fleet_id)
    result = recall_source.get_warranty_claims(fleet_id, cache)
    if not result.get("available"):
        if result.get("reason") != "not_in_cohort":
            return _view_unavailable(lifecycle_cache.ViewUnavailable(
                lifecycle_cache.REASON_UNEXPECTED_SHAPE, result.get("lastComputedAt"),
            ))
    return _ok(result)


# --------------------------------------------------------------------------- #
# Simulated fleet operator return-to-service (spec 2026-11-02-fi-ground-book-return D5)
# --------------------------------------------------------------------------- #
_SIM_OPERATOR_FLEET_IDS_ENV = "SIM_OPERATOR_FLEET_IDS"


def _handle_sim_operator_return(context: Any) -> dict[str, Any]:
    """EventBridge task: return eligible FI-fault-grounded vehicles to service.

    Fleet IDs come from ``SIM_OPERATOR_FLEET_IDS`` (comma-separated).  Each must
    match ``groundings._PRINTABLE_RE``; invalid IDs are logged and skipped.  An
    absent or blank env var is a no-op (log and return).
    """
    raw = os.environ.get(_SIM_OPERATOR_FLEET_IDS_ENV, "")
    if not raw.strip():
        _LOG.info("sim-operator-return: %s absent or empty — nothing to do", _SIM_OPERATOR_FLEET_IDS_ENV)
        return {"status": "skipped", "reason": "no_fleet_ids"}

    fleet_ids: list[str] = []
    for part in raw.split(","):
        fid = part.strip()
        if not fid:
            continue
        if not groundings._PRINTABLE_RE.match(fid):
            _LOG.warning("sim-operator-return: invalid fleet id %r — skipped", fid)
            continue
        fleet_ids.append(fid)

    if not fleet_ids:
        _LOG.info("sim-operator-return: no valid fleet ids after validation — nothing to do")
        return {"status": "skipped", "reason": "no_valid_fleet_ids"}

    if context is not None and hasattr(context, "get_remaining_time_in_millis"):
        deadline_fn: Any = lambda: context.get_remaining_time_in_millis() / 1000.0
    else:
        deadline_fn = lambda: 9999.0  # noqa: E731

    # Per-run caches: one S3 load per VIN shard per run (spec D6), local to this call so a warm
    # Lambda's next run loads again (pinned by test_sim_operator_f2.py TestCachesLastOneRun).
    # A refresh that publishes mid-run leaves the run on the view it loaded (the answer it
    # would have got minutes earlier); fault_repair_blockers and the recall loader still check
    # that view's freshness on every call using its own computed_at.
    _recall_run: dict[int, "dict | None"] = {}
    _health_run: dict[int, dict] = {}

    def _cached_recall(v: str) -> "dict | None":
        shard = health_refresh.vin_shard(v)
        if shard not in _recall_run:
            _recall_run[shard] = _load_recall_cache(vin=v)
        return _recall_run[shard]

    def _cached_health(v: str) -> dict:
        shard = health_refresh.vin_shard(v)
        if shard not in _health_run:
            _health_run[shard] = _health_views("faults", "faults", shard=shard)[0]
        return _health_run[shard]

    try:
        result = sim_operator.run(
            _utcnow(), deadline_fn,
            table_fn=_table,
            groundings_table=os.environ.get("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE),
            fleets_table=os.environ.get("FLEETS_TABLE_NAME", _FLEETS_TABLE),
            fleet_ids=fleet_ids,
            recall_cache_fn=_cached_recall,
            health_view_fn=_cached_health,
        )
    except Exception:
        _emit_sim_operator_metrics({"returned": 0, "errors": 1, "deadline_cut": False}, 0)
        raise
    _LOG.info("fi_sim_operator: run summary %s", json.dumps(result, sort_keys=True, default=str))
    _emit_sim_operator_metrics(result, 1)
    return {"status": "ok", **result}


METRIC_SIM_OPERATOR_RETURNED = "SimOperatorReturned"
METRIC_SIM_OPERATOR_ERRORS = "SimOperatorErrors"
METRIC_SIM_OPERATOR_DEADLINE_CUT = "SimOperatorDeadlineCut"
METRIC_SIM_OPERATOR_RUN_COMPLETED = "SimOperatorRunCompleted"


def _emit_sim_operator_metrics(result: dict[str, Any], run_completed: int = 0) -> None:
    """EMF record for one stand-in run; ``ui_stack.py``'s stand-in alarm reads the errors metric.

    Never raises.
    """
    import time as _time  # noqa: PLC0415
    try:
        record = {
            "_aws": {
                "Timestamp": int(_time.time() * 1000),
                "CloudWatchMetrics": [{"Namespace": _METRICS_NAMESPACE, "Dimensions": [["Stage"]], "Metrics": [
                    {"Name": METRIC_SIM_OPERATOR_RETURNED, "Unit": "Count"},
                    {"Name": METRIC_SIM_OPERATOR_ERRORS, "Unit": "Count"},
                    {"Name": METRIC_SIM_OPERATOR_DEADLINE_CUT, "Unit": "Count"},
                    {"Name": METRIC_SIM_OPERATOR_RUN_COMPLETED, "Unit": "Count"},
                ]}],
            },
            "Stage": os.environ.get("ADP_STAGE") or "unknown",
            METRIC_SIM_OPERATOR_RETURNED: int(result.get("returned") or 0),
            METRIC_SIM_OPERATOR_ERRORS: int(result.get("errors") or 0),
            METRIC_SIM_OPERATOR_DEADLINE_CUT: int(bool(result.get("deadline_cut"))),
            METRIC_SIM_OPERATOR_RUN_COMPLETED: int(run_completed),
        }
        print(json.dumps(record, separators=(",", ":")), flush=True)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("sim operator metrics not emitted: %s", type(exc).__name__)


# --------------------------------------------------------------------------- #
def handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    # Record monotonic start time once so both refresh functions share the same
    # deadline origin.  Request-path routes do not use this.
    _handler_start = _monotonic()

    if event.get(_REFRESH_TASK_KEY) == _REFRESH_TASK:
        return _refresh_lifecycle_cache(_start=_handler_start)

    if event.get(_REFRESH_TASK_KEY) == _REFRESH_RECALL_TASK:
        return _refresh_recall_cache(_start=_handler_start)

    if event.get(_REFRESH_TASK_KEY) == _REFRESH_HEALTH_TASK:
        return _refresh_health_cache(_start=_handler_start)

    if event.get(_REFRESH_TASK_KEY) == _REFRESH_POPULATION_TASK:
        return _refresh_population_cache(_start=_handler_start)

    if event.get(_REFRESH_TASK_KEY) == _REFRESH_REBALANCE_TASK:
        return _refresh_rebalance_cache(_start=_handler_start)

    if event.get(_REFRESH_TASK_KEY) == _SIM_OPERATOR_RETURN_TASK:
        return _handle_sim_operator_return(context)

    # ADP rollup refresh — spec D3 (EventBridge task, not an API Gateway event)
    if event.get(_REFRESH_TASK_KEY) == _REFRESH_ADP_TASK:
        _adp_deadline = _refresh_deadline(_handler_start)
        try:
            result = adp_rollup.refresh_adp_rollup(
                poll_interval=_REFRESH_POLL_INTERVAL,
                deadline=_adp_deadline,
                clock=_monotonic,
            )
        except RuntimeError:
            # refresh_adp_rollup already logs and wraps the inner exception type.
            # Re-raise the same RuntimeError without double-wrapping.
            _emit_adp_rollup_refresh_metrics(succeeded=False)
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.error(
                "adp rollup refresh failed: %s\n%s",
                type(exc).__name__,
                "".join(traceback.format_tb(exc.__traceback__)),
            )
            _emit_adp_rollup_refresh_metrics(succeeded=False)
            raise RuntimeError(
                f"adp rollup refresh failed: {type(exc).__name__}"
            ) from None
        _LOG.info(
            "adp rollup refreshed: computedAt=%s",
            result.get("computedAt"),
        )
        _emit_adp_rollup_refresh_metrics(succeeded=True)
        return {"status": "refreshed", "computedAt": result.get("computedAt")}

    method = event.get("httpMethod", "GET")
    resource = event.get("resource", event.get("path", ""))
    params = event.get("pathParameters") or {}
    qs = event.get("queryStringParameters") or {}
    try:
        body = json.loads(event["body"]) if event.get("body") else {}
    except (ValueError, TypeError):
        return _err(400, "Malformed JSON body")

    # Retired PM schedule writes (G7-D6): 410 for every caller before any table read.
    if _is_retired_pm_write(method, resource):
        return _err(410, _PM_SCHEDULES_GONE)

    try:
        # Rule-approved moves (stage E Group 8, U6): an IAM-signed call on the internal
        # API carries no Cognito claims, so it is dispatched before the fleet gate and
        # checks its own caller (AVX spec group8-notes G8-D1..D4).
        if method == "POST" and resource == moves.INTERNAL_MOVES_RESOURCE:
            return moves.create_internal_move(
                event, body,
                table_fn=_table,
                tables={
                    "avx_actions": os.environ.get("AVX_ACTIONS_TABLE_NAME", _AVX_ACTIONS_TABLE),
                    "approval_rules": os.environ.get("AVX_APPROVAL_RULES_TABLE_NAME", ""),
                    "moves": os.environ.get("VEHICLE_MOVES_TABLE_NAME", _VEHICLE_MOVES_TABLE),
                    "vehicles": os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE),
                    "groundings": os.environ.get("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE),
                    "locations": os.environ.get("FLEET_LOCATIONS_TABLE_NAME", _FLEET_LOCATIONS_TABLE),
                },
                bounds_loader=_auto_approval_bounds,
                role_arn=os.environ.get("AVX_AUTO_APPROVER_ROLE_ARN", ""),
                now=_utcnow(),
            )

        # Simulated-fleet-operator groundings (spec D10f): IAM-signed, dispatched before the
        # fleet gate, checks its own caller (role_arn from AVX_SIM_OPERATOR_ROLE_ARN).
        if method == "POST" and resource == internal_groundings.INTERNAL_GROUNDINGS_RESOURCE:
            return internal_groundings.create_internal_grounding(
                event, body,
                table_fn=_table,
                tables={
                    "avx_actions": os.environ.get("AVX_ACTIONS_TABLE_NAME", _AVX_ACTIONS_TABLE),
                    "vehicles": os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE),
                    "groundings": os.environ.get("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE),
                },
                role_arn=os.environ.get("AVX_SIM_OPERATOR_ROLE_ARN", ""),
                now=_utcnow(),
            )

        # Maker diagnostic reads (spec 2026-11-10-quality-agent-sovd-reads D1): IAM-signed by
        # the AVX Tier 2 job, dispatched before the fleet gate, checks its own caller.
        if method == "POST" and resource in (
            internal_diagnostic_reads.INTERNAL_DIAGNOSTIC_READS_RESOURCE,
            internal_diagnostic_reads.INTERNAL_DIAGNOSTIC_RESULTS_RESOURCE,
        ):
            _dr_tables = {
                "vehicles": os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE),
                "commands": os.environ.get("COMMANDS_TABLE_NAME", ""),
            }
            _dr_role = os.environ.get("AVX_TIER2_ROLE_ARN", "")
            if not _dr_tables["commands"]:
                return _err(503, "Diagnostic reads aren't configured")
            if resource == internal_diagnostic_reads.INTERNAL_DIAGNOSTIC_READS_RESOURCE:
                import boto3 as _boto3  # lazy: no AWS client at import (seam tests)
                return internal_diagnostic_reads.dispatch_reads(
                    event, body, role_arn=_dr_role, tables=_dr_tables,
                    iot_client=_boto3.client("iot-data"),
                    now=datetime.datetime.now(datetime.timezone.utc),
                )
            return internal_diagnostic_reads.read_results(
                event, body, role_arn=_dr_role, tables=_dr_tables,
            )

        # Vehicle-maker routes (stage D 8.1, G8-D3): their own maker check, before the
        # fleet gate, so a fleet group gets the population 403 and no fleet rule applies.
        if maker.is_population_route(resource):
            return maker.handle(event, method, resource, params, qs, body)

        # Fleet-scope authorization for /api/v1/fleet-intelligence/* — every
        # route below is scoped by a caller-supplied fleetId (or scheduleId
        # for pm/complete); pre-fix, the Lambda took that scope on trust.
        # See issues/2026-09-25-fleet-intelligence-routes-trust-caller-fleet-id/.
        authz_403 = _authorize_or_403(event, method, resource, params, qs, body)
        if authz_403 is not None:
            return authz_403

        # Fleet health (stage D, G7): exact resource matches before the generic endswith checks
        claims = _auth.claims_from_event(event)
        if method == "GET" and resource == "/api/v1/fleet-intelligence/faults":
            return _handle_faults_get(qs, claims)
        if method == "GET" and resource == "/api/v1/fleet-intelligence/faults/summary":
            return _handle_faults_summary_get(qs, claims)
        if method == "GET" and resource == "/api/v1/fleet-intelligence/vehicles/{vin}/faults":
            return _handle_vehicle_faults_get(params.get("vin", ""), qs, claims)
        if method == "GET" and resource == "/api/v1/fleet-intelligence/health-findings":
            return _handle_health_findings_get(qs, claims)
        # Rebalancing routes (stage E, G7E-D3, D5, D6): exact matches before generic endswith.
        if method == "GET" and resource == "/api/v1/fleet-intelligence/locations":
            fleet_id = (qs.get("fleetId") or "").strip()
            if not fleet_id:
                return _err(400, "fleetId is required")
            return _ok(rebalance_source.locations_response(
                fleet_id, _table,
                os.environ.get("FLEET_LOCATIONS_TABLE_NAME", _FLEET_LOCATIONS_TABLE),
                os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE),
                os.environ.get("FLEETS_TABLE_NAME", _FLEETS_TABLE),
            ))
        if method == "GET" and resource == "/api/v1/fleet-intelligence/utilization":
            fleet_id = (qs.get("fleetId") or "").strip()
            if not fleet_id:
                return _err(400, "fleetId is required")
            # G9-D4: rental → rental view (basis "on_rent"); depot → depot view (basis "trips");
            # neither → depot_response with "Fleet utilization applies to..." message.
            fleets_table = os.environ.get("FLEETS_TABLE_NAME", _FLEETS_TABLE)
            try:
                kind = rebalance_source.fleet_rebalance_kind(fleet_id, _table, fleets_table)
            except rebalance_source.FleetTypeUnavailable as exc:
                _LOG.error("rebalancing fleet type unreadable on /utilization: %s", exc)
                return _ok(rebalance_source.unavailable_response(lifecycle_cache.REASON_READ_FAILED))
            if kind == "neither":
                # G9-D7: fleetKind on every 200 answer where kind is known.
                return _ok({**rebalance_source.depot_response("utilization", fleet_id),
                            "fleetKind": "neither"})
            # Both rental and depot kinds load the utilization view (different content, same key).
            try:
                view = rebalance_source.load("utilization", fleet_id)
            except lifecycle_cache.ViewUnavailable as exc:
                # G9-D7: fleetKind on the unavailable body (kind is known).
                return _ok({**rebalance_source.unavailable_response(exc.reason, exc.last_computed_at),
                            "fleetKind": kind})
            # S1: a view whose basis doesn't match the fleet's kind (e.g. stale from a
            # fleet-type change) returns unavailable rather than the wrong layout.
            view_basis = view.get("basis", "on_rent")  # missing basis ≡ "on_rent"
            expected_basis = "trips" if kind == "depot" else "on_rent"
            if view_basis != expected_basis:
                _LOG.warning(
                    "utilization view basis mismatch for %s: fleet kind %s, view basis %s",
                    fleet_id, kind, view_basis,
                )
                return _ok({**rebalance_source.unavailable_response(
                    lifecycle_cache.REASON_UNEXPECTED_SHAPE,
                    view.get("computed_at"),
                ), "fleetKind": kind})
            try:
                # G9-D7: fleetKind on the data body (kind is known).
                return _ok({**rebalance_source.utilization_response(fleet_id, qs, view),
                            "fleetKind": kind})
            except lifecycle_cache.ViewUnavailable as exc:
                # S-c2-3: a malformed view (missing required keys) raises ViewUnavailable;
                # return 200 unavailable with fleetKind so the rental/depot layout is preserved.
                return _ok({**rebalance_source.unavailable_response(exc.reason, exc.last_computed_at),
                            "fleetKind": kind})
            except ValueError as exc:
                return _err(400, str(exc))
        if method == "GET" and resource == "/api/v1/fleet-intelligence/demand":
            fleet_id = (qs.get("fleetId") or "").strip()
            if not fleet_id:
                return _err(400, "fleetId is required")
            not_rental = _rebalance_fleet_gate("demand", fleet_id)
            if not_rental is not None:
                return not_rental
            try:
                view = rebalance_source.load("demand", fleet_id)
            except lifecycle_cache.ViewUnavailable as exc:
                return _ok(rebalance_source.unavailable_response(exc.reason, exc.last_computed_at))
            try:
                return _ok(rebalance_source.demand_response(fleet_id, qs, view))
            except ValueError as exc:
                return _err(400, str(exc))
        if method == "GET" and resource == "/api/v1/fleet-intelligence/gaps":
            fleet_id = (qs.get("fleetId") or "").strip()
            if not fleet_id:
                return _err(400, "fleetId is required")
            not_rental = _rebalance_fleet_gate("gaps", fleet_id)
            if not_rental is not None:
                return not_rental
            try:
                view = rebalance_source.load("gaps", fleet_id)
            except lifecycle_cache.ViewUnavailable as exc:
                return _ok(rebalance_source.unavailable_response(exc.reason, exc.last_computed_at))
            try:
                return _ok(rebalance_source.gaps_response(fleet_id, qs, view))
            except ValueError as exc:
                return _err(400, str(exc))
        if method == "GET" and resource == "/api/v1/fleet-intelligence/moves":
            fleet_id = (qs.get("fleetId") or "").strip()
            if not fleet_id:
                return _err(400, "fleetId is required")
            def _outcomes_loader():
                view = rebalance_source.load("outcomes", fleet_id)
                return view.get("rows") or []
            return moves.list_moves(
                fleet_id, qs,
                table_fn=_table,
                moves_table=os.environ.get("VEHICLE_MOVES_TABLE_NAME", _VEHICLE_MOVES_TABLE),
                outcomes_loader=_outcomes_loader,
            )
        if method == "POST" and resource == "/api/v1/fleet-intelligence/moves":
            return moves.create_move(
                body, claims,
                table_fn=_table,
                tables={
                    "avx_actions": os.environ.get("AVX_ACTIONS_TABLE_NAME", _AVX_ACTIONS_TABLE),
                    "moves": os.environ.get("VEHICLE_MOVES_TABLE_NAME", _VEHICLE_MOVES_TABLE),
                    "vehicles": os.environ.get("VEHICLES_TABLE_NAME", _VEHICLES_TABLE),
                    "groundings": os.environ.get("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE),
                    "locations": os.environ.get("FLEET_LOCATIONS_TABLE_NAME", _FLEET_LOCATIONS_TABLE),
                },
                now=_utcnow(),
            )
        if resource == "/api/v1/fleet-intelligence/pm/plans" and method in ("GET", "POST"):
            return _handle_pm_plans(method, qs, body, claims)
        if method == "PUT" and resource == "/api/v1/fleet-intelligence/pm/plans/{planId}":
            return _handle_pm_plan_update(params.get("planId", ""), qs, body, claims)
        if method == "POST" and resource == "/api/v1/fleet-intelligence/pm/plans/{planId}/complete":
            return _handle_pm_plan_complete(params.get("planId", ""), body, claims)
        # G6-5 recall/warranty read routes — exact resource match before generic endswith checks
        if method == "GET" and resource == "/api/v1/fleet-intelligence/recalls":
            return _handle_recalls_get(qs)
        if method == "GET" and "/recalls/" in resource and resource.endswith("/vehicles"):
            return _handle_campaign_vehicles_get(params.get("campaignId", ""), qs)
        if method == "GET" and "/vehicles/" in resource and resource.endswith("/recalls"):
            return _handle_vehicle_recalls_get(
                params.get("vin", ""), qs, _auth.claims_from_event(event)
            )
        if method == "GET" and "/vehicles/" in resource and resource.endswith("/coverage"):
            return _handle_vehicle_coverage_get(
                params.get("vin", ""), qs, _auth.claims_from_event(event)
            )
        if method == "GET" and resource == "/api/v1/fleet-intelligence/warranty/summary":
            return _handle_warranty_summary_get(qs)
        if method == "GET" and resource == "/api/v1/fleet-intelligence/warranty/claims":
            return _handle_warranty_claims_get(qs)
        if method == "GET" and resource.endswith("/cpm"):
            return _handle_cpm(qs)
        if method == "GET" and resource.endswith("/cpm/outliers"):            return _handle_cpm_outliers(qs)
        if method == "GET" and resource.endswith("/cost"):
            return _handle_cost(qs)
        if method == "GET" and resource == "/api/v1/fleet-intelligence/energy":
            return _handle_energy(qs)
        if method == "GET" and resource.endswith("/cost-actions"):
            return _handle_cost_actions_get(qs, _auth.claims_from_event(event))
        if method == "GET" and resource.endswith("/lifecycle"):
            return _handle_fleet_lifecycle(qs)
        if method == "GET" and "/lifecycle/" in resource:
            return _handle_lifecycle(params.get("vehicleId", ""), qs)
        if method == "GET" and resource.endswith("/pm/schedules"):
            return _handle_pm_schedules_get(qs, claims)
        if method == "GET" and resource.endswith("/pm/compliance"):
            return _handle_pm_compliance(qs, claims)
        if method == "POST" and resource.endswith("/cost-actions"):
            return _handle_cost_actions(body, _auth.claims_from_event(event))
        if method == "POST" and resource == "/api/v1/fleet-intelligence/groundings":
            return _handle_groundings_create(body, _auth.claims_from_event(event))
        if method == "POST" and resource.endswith("/return-to-service"):
            return _handle_groundings_rts(
                params.get("vehicleId", ""), body, _auth.claims_from_event(event)
            )
        if method == "POST" and resource == "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service-override":
            return _handle_groundings_rts_override(
                params.get("vehicleId", ""), body, _auth.claims_from_event(event),
                _bearer_token(event.get("headers") or {}),
            )
        if method == "POST" and resource == "/api/v1/fleet-intelligence/groundings/{vehicleId}/override-bookings":
            return _handle_override_bookings(
                params.get("vehicleId", ""), body, _auth.claims_from_event(event),
                _bearer_token(event.get("headers") or {}),
            )
        return _err(404, f"No route for {method} {resource}")
    except lifecycle_cache.ViewUnavailable as exc:
        # No published view for this request (before the first refresh, or after
        # MAX_AGE_SECONDS of failed refreshes). Never an Athena read: that is what
        # used to take the request past API Gateway's 29 s.
        return _view_unavailable(exc)
    except Exception as exc:  # noqa: BLE001 - surface a clean 500, never a stack trace
        # Log the traceback FRAMES, never the exception message.
        #
        # `_LOG.exception(...)` / `exc_info=True` writes `str(exc)` into
        # CloudWatch, and exception messages in this module's dependencies embed
        # customer data: `cpm.group_cpm_by` used to echo an entire ADP row, and
        # `AthenaCursorError` carries Athena's StateChangeReason, which echoes
        # offending literals on TYPE_MISMATCH. That is a cross-boundary leak —
        # CloudWatch Logs read permission is far broader than this API's
        # Cognito-group authz, so data the caller could never fetch lands
        # somewhere more people can read. Latent while
        # ADP_DATA_PROVENANCE=simulated; live the moment a stage reads measured
        # customer data.
        #
        # `traceback.format_tb` yields file/line/function frames ONLY, with no
        # exception message, so this is safe by construction rather than by
        # auditing every upstream message forever. The type name is logged
        # separately and is not sensitive.
        #
        # Security review W-SEC-1, Group 5 cycle 1. The original fix used
        # `_LOG.exception`, and its test asserted the secret was absent from the
        # RESPONSE while never checking the LOG — an assertion adjacent to the
        # property it named, in the guard written to prevent exactly that.
        _LOG.error(
            "unhandled error in fleet-intelligence handler: %s\n%s",
            type(exc).__name__,
            "".join(traceback.format_tb(exc.__traceback__)),
        )
        return _err(500, f"Internal error: {type(exc).__name__}")
