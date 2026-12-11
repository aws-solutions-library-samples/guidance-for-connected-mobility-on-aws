# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Managed-fleet history backfill and daily top-up (ADP stage 2, tasks 5.2 and 5.6).

Exposed surface:
  WRITER, WRITER_VERSION, writer_version_for(library, duty)
  build_trip_id(*, vehicle_id, start_time, ordinal, writer_version) -> str
  build_event_id(*, vehicle_id, event_time, ordinal, writer_version) -> str
  should_skip_vehicle(vehicle, run_date=None) -> bool
  load_duty_cycle(path=None) -> dict
  rental_drives_on_day(vehicle_id, day, days_per_week) -> bool   (task 5.5 (a))
  BookingSource (ABC)
  StaticBookingSource(bookings)
  AthenaBookingSource(stage, region, workgroup, results_bucket)
  build_trips_for_vehicle(vehicle, fleet_type, day_count, ...) -> list[dict]
  plan_writes_for_vehicle(vehicle, run_date, window_days, ...) -> list[dict]
  run_backfill(*, dry_run, vehicles, ..., mode, time_left_s) -> dict
  main(argv) -> int   (the CLI; exit 0 / 1 / 2 = done / a vehicle failed / refused)
  _adapter_context(seed_str, frozen_now, planned_route)  (context manager)
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import importlib.util as _importlib_util
import io
import json
import os
import random as _random_mod
import re
import re as _re
import sys
import time
from abc import ABC, abstractmethod
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3
import yaml

# ── Public constants ──────────────────────────────────────────────────────────
WRITER: str = 'backfill_managed_fleet_history'
WRITER_VERSION: str = 'v1'

# ── Booking lookback (fix-10) ─────────────────────────────────────────────────
# Stage E's longest rental booking: drawn from Exponential(avg_days) where the
# maximum average is 3.2 days (airport location type, per
# platform-foundation/source/data-products/fleet_bookings/demand_model.py
# _AVG_BOOKING_DAYS).  The 99.99th-percentile of Exp(3.2) is ~30 days, which
# aligns with parameters.yaml:forecast_horizon_days=30.  Pin at 30 days so the
# Athena start_at lower-bound excludes bookings that cannot overlap the window.
_BOOKING_LOOKBACK_DAYS: int = 30

# ── Paths ─────────────────────────────────────────────────────────────────────
_HERE = Path(__file__).parent
_DUTY_CYCLE_PATH = _HERE.parent / 'config' / 'duty_cycle.yaml'
_SIM_PATH = str(_HERE.parent.parent / 'services' / 'simulation')

# ── Fleet-intelligence naming (imported by path; do NOT edit that file) ───────
_NAMING_PATH = _HERE.parent / 'stacks' / '_fleet_intelligence_naming.py'


def _load_naming_module():
    """Import deployment/stacks/_fleet_intelligence_naming.py by path."""
    spec = _importlib_util.spec_from_file_location(
        '_fleet_intelligence_naming', str(_NAMING_PATH)
    )
    mod = _importlib_util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_naming_mod = None  # module-level cache


def _naming():
    """Return the cached naming module."""
    global _naming_mod
    if _naming_mod is None:
        _naming_mod = _load_naming_module()
    return _naming_mod

# Demo fleet → injector fleet_type (for the adapter vehicle structure)
_FLEET_TO_INJECTOR_TYPE: dict[str, str] = {
    'demo-lastmile-delivery': 'delivery',
    'demo-field-service': 'service',
    'demo-city-public': 'commuter',
    'demo-rental-carshare': 'rental',
}

# Rental fleet id
_RENTAL_FLEET_ID = 'demo-rental-carshare'


# ── Car-share members (rental drivers) ────────────────────────────────────────
# Issue 2026-10-20-safety-rules-without-json-fields (user's option C, ~5,700
# members): each rental car has RENTAL_MEMBERS_PER_VEHICLE members of its own,
# drivers rows in the rental fleet with ids derived from the car's vehicleId. A
# rental trip goes to one of its car's members, chosen from the trip id.
#
# No member is ever on two overlapping trips: a member belongs to exactly one car
# (the ids are a function of that car's vehicleId), and one car's trips never
# overlap (placed one after another in each booking; verified on all 342,593
# backfilled trips 2026-10-20). The live tier does not drive rental cars.
RENTAL_MEMBER_PREFIX = 'DRV-RNT-'
RENTAL_MEMBERS_PER_VEHICLE = 2


def rental_member_ids(vehicle_id: str) -> list[str]:
    """The ids of *vehicle_id*'s car-share members (deterministic, sorted)."""
    h = hashlib.sha256(f"rental-member|{vehicle_id}".encode()).hexdigest()[:10].upper()
    return [f"{RENTAL_MEMBER_PREFIX}{h}-{k}" for k in range(1, RENTAL_MEMBERS_PER_VEHICLE + 1)]


def rental_member_for_trip(members: list | None, trip_id: str) -> str | None:
    """The member who drives *trip_id*, from its car's *members*; None if it has none."""
    if not members:
        return None
    ordered = sorted(members)
    draw = int(hashlib.sha256(f"rental-member-trip|{trip_id}".encode()).hexdigest()[:8], 16)
    return ordered[draw % len(ordered)]


# ── Deterministic ID builders ─────────────────────────────────────────────────


def build_trip_id(
    *,
    vehicle_id: str,
    start_time: int,
    ordinal: int,
    writer_version: str,
) -> str:
    """SHA-256 hex of ``vehicle_id:start_time:ordinal:writer_version``.

    Re-running with the same inputs produces the same id (D7 idempotency).
    """
    raw = f"{vehicle_id}:{int(start_time)}:{int(ordinal)}:{writer_version}"
    return hashlib.sha256(raw.encode()).hexdigest()


def build_event_id(
    *,
    vehicle_id: str,
    event_time: int,
    ordinal: int,
    writer_version: str,
) -> str:
    """SHA-256 hex of ``vehicle_id:event_time:ordinal:writer_version``."""
    raw = f"{vehicle_id}:{int(event_time)}:{int(ordinal)}:{writer_version}"
    return hashlib.sha256(raw.encode()).hexdigest()


def duty_cycle_digest(duty: dict) -> str:
    """sha256 of the duty cycle as loaded (canonical JSON), so any value change shows."""
    canonical = json.dumps(duty, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def writer_version_for(library: dict, duty: dict) -> str:
    """The ``writerVersion`` a run stamps on its rows: ``WRITER_VERSION`` plus its inputs' hash.

    Review cycle 1 W6. A trip id hashes its start time, and start times come
    from the route library (durations) and the duty cycle (windows, counts).
    With only ``WRITER_VERSION`` in the ids, a re-run of own days after a
    library rebuild or a duty-cycle change would write those days under new ids
    and leave the old rows: duplicates the count-back cannot see. With the
    inputs in the version (and so in every id), such a day holds another
    version's rows and is skipped, and the old version's interval counts as
    covered elsewhere.
    """
    inputs = f"{WRITER_VERSION}|{_route_library().digest(library)}|{duty_cycle_digest(duty)}"
    return f"{WRITER_VERSION}.{hashlib.sha256(inputs.encode()).hexdigest()[:12]}"


# ── Duty-cycle loader ─────────────────────────────────────────────────────────


def load_duty_cycle(path: Any = None) -> dict:
    """Load the shared duty-cycle YAML.

    *path* defaults to ``deployment/config/duty_cycle.yaml`` relative to this
    script.  Raises ``FileNotFoundError`` or ``ValueError`` on bad input.
    """
    p = Path(path) if path else _DUTY_CYCLE_PATH
    with open(p) as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"duty_cycle.yaml is not a mapping: {p}")
    return data


# ── Skip guard ────────────────────────────────────────────────────────────────


def should_skip_vehicle(vehicle: dict, run_date: str | None = None) -> bool:
    """Return True if the vehicle is not yet in service on *run_date*.

    Reads ``in_service_date`` (preferred) or ``purchaseDate`` (stage 1 alias).
    A vehicle with neither key is skipped (fail-closed).

    The backfill window is ``[run_date − 90, run_date)``; a vehicle entering
    service on *run_date* itself has no days in the window, so ``isd >=
    run_date`` → skip.
    """
    if run_date is None:
        run_date = datetime.date.today().isoformat()
    isd = vehicle.get('in_service_date') or vehicle.get('purchaseDate')
    if not isd:
        return True
    return str(isd) >= run_date


# ── Booking sources ───────────────────────────────────────────────────────────


class BookingSource(ABC):
    """Abstract interface over the booking data source."""

    @abstractmethod
    def get_bookings_for_vin(self, vin: str, start_date: str, end_date: str) -> list:
        """Return all booking rows for *vin* overlapping [start_date, end_date]."""

    @abstractmethod
    def get_bookings_for_date(self, date: str) -> list:
        """Return ALL booking rows (any VIN/null) whose start_at is on *date*.

        Used by is_settled to check for pending rows that have no VIN.
        """

    def is_settled(self, vin: str, date: str) -> bool:
        """A day is settled iff it has ≥1 request starting on that date and
        none of those requests is pending.

        Fix-10: check ALL rows for the date (including null-VIN pending rows),
        not just rows matching *vin*.  Pending rows have no VIN; a per-VIN
        check can never see them.
        """
        all_rows = self.get_bookings_for_date(date)
        if not all_rows:
            return False
        return all(b.get('outcome') != 'pending' for b in all_rows)

    def fulfilled_for_day(self, vin: str, date: str) -> list:
        """Return fulfilled bookings for *vin* whose window overlaps *date*.

        Fix-10: use timestamp overlap instead of [:10] date comparison.
        """
        day = datetime.date.fromisoformat(date)
        utc = datetime.timezone.utc
        day_start = datetime.datetime(day.year, day.month, day.day, tzinfo=utc)
        day_end = day_start + datetime.timedelta(days=1)

        result = []
        for b in self.get_bookings_for_vin(vin, date, date):
            if b.get('outcome') != 'fulfilled':
                continue
            # Athena returns zone-less UTC timestamps; a row that does not parse
            # fails the run (fail closed) rather than falling back to dates.
            b_start = _parse_ts(b['start_at'])
            b_end = _parse_ts(b['end_at'])
            if b_start < day_end and b_end > day_start:
                result.append(b)
        return result


class StaticBookingSource(BookingSource):
    """In-process booking source backed by a pre-loaded list (tests and dry-run)."""

    def __init__(self, bookings: list) -> None:
        self._bookings = list(bookings)
        self._by_vin, self._by_start_date = _index_bookings(self._bookings)

    def get_bookings_for_vin(self, vin: str, start_date: str, end_date: str) -> list:
        result = []
        for b in self._by_vin.get(vin, ()):
            b_start = (b.get('start_at') or '')[:10]
            b_end = (b.get('end_at') or '')[:10]
            if b_end >= start_date and b_start <= end_date:
                result.append(b)
        return result

    def get_bookings_for_date(self, date: str) -> list:
        """All bookings (any VIN) whose start_at date equals *date*.

        Fix-10: null-VIN pending rows are included so is_settled correctly
        sees fleet-wide pending.
        """
        return list(self._by_start_date.get(date, ()))


def _index_bookings(rows: list) -> tuple[dict, dict]:
    """Index booking rows once by VIN and by start date (review cycle 1 W1).

    Every per-vehicle-day lookup then reads one bucket instead of scanning
    every cached row (about 180,000 for the rental fleet's window).
    """
    by_vin: dict = {}
    by_start_date: dict = {}
    for b in rows:
        if b.get('vin'):
            by_vin.setdefault(b['vin'], []).append(b)
        by_start_date.setdefault((b.get('start_at') or '')[:10], []).append(b)
    return by_vin, by_start_date


_LOCATION_ID_SHAPE = re.compile(r'^[A-Za-z0-9_-]{1,128}$')
_ISO_DATE_SHAPE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def _athena_string_params(location_ids: list, dates: list) -> list:
    """Athena ``ExecutionParameters`` for string values: each one single-quoted.

    Athena substitutes parameters as SQL literals, so a string must arrive as
    ``'value'`` (AWS docs; CMS ``services/fleet_intelligence/adp_source.py``,
    D2 Measurement 2); an unquoted ``2026-07-01`` is arithmetic and an unquoted
    location id is a column name. Values are shape-checked first, so none can
    carry a quote (stage E: location ids are letters, digits, ``-`` and ``_``).
    """
    out = []
    for v in location_ids:
        if not _LOCATION_ID_SHAPE.fullmatch(str(v)):
            raise Refused(f'refusing a location id of unexpected shape: {v!r}')
        out.append(f"'{v}'")
    for v in dates:
        if not _ISO_DATE_SHAPE.fullmatch(str(v)):
            raise Refused(f'refusing a date of unexpected shape: {v!r}')
        out.append(f"'{v}'")
    return out


class AthenaBookingSource(BookingSource):
    """Reads ``booking_requests`` from ADP's Athena workgroup.

    Call ``prefetch(fleet_id, start_date, end_date)`` **once** before any
    per-VIN lookups.  That issues a single parameterised Athena query for the
    fleet's bookings in the window (by ``fleet_id``, never by a list of known
    locations: a booking at a location the run does not know must reach the
    planner's unknown-location check, review cycle 2 W1), pages ``GetQueryResults`` to exhaustion, and caches
    every row.  Subsequent ``get_bookings_for_vin`` calls answer from memory
    (zero additional ``StartQueryExecution`` calls).

    Fix-10: workgroup and results location are derived from
    ``_fleet_intelligence_naming.workgroup_name`` /
    ``results_output_location`` so CMS's own Athena stack is used.
    ``stage`` is validated as ``^[a-z0-9]+$`` before being interpolated into
    the database name.  ``start_at`` is lower-bounded by ``_BOOKING_LOOKBACK_DAYS``
    so the scan does not read all historical bookings.
    """

    _PREFETCH_QUERY = (
        "SELECT request_id, fleet_id, location_id, requested_at,"
        " start_at, end_at, booking_type, lead_time_days,"
        " outcome, vin, event_id"
        " FROM adp_{stage}_fleet_rebalance.booking_requests"
        " WHERE fleet_id = ?"
        " AND date(start_at) >= date(?)"    # lower bound: window_start - lookback
        " AND date(start_at) <= date(?)"
        " AND date(end_at)   >= date(?)"
    )

    def __init__(
        self,
        stage: str,
        region: str | None = None,
        workgroup: str | None = None,
        results_location: str | None = None,
        account: str | None = None,
        # Legacy kwarg kept for callers that pass results_bucket by name.
        results_bucket: str | None = None,
    ) -> None:
        nm = _naming()
        nm._validate_stage(stage)   # fix-10: raises on non-lowercase-alnum
        self._stage = stage
        self._region = region or nm.ADP_REGION
        self._workgroup = workgroup or nm.workgroup_name(stage)
        if results_location:
            self._results_location = results_location
        elif account:
            self._results_location = nm.results_output_location(stage, account)
        elif results_bucket:
            self._results_location = f's3://{results_bucket}/backfill-queries/'
        else:
            # Best-effort without account; callers should pass account.
            self._results_location = nm.results_output_location(stage, '000000000000')
        self._rows: list[dict] = []
        self._by_vin: dict = {}
        self._by_start_date: dict = {}
        self._prefetched: bool = False

    # ── Prefetch (one Athena query for the whole window) ──────────────────────

    def prefetch(
        self,
        fleet_id: str,
        start_date: str,
        end_date: str,
    ) -> None:
        """Fetch all of *fleet_id*'s bookings overlapping [start_date, end_date].

        Fix-10: lower-bounds start_at by _BOOKING_LOOKBACK_DAYS so bookings
        that started before the window but may still be active are included,
        while very old rows are excluded.  All non-stage values are passed as
        ExecutionParameters (parameterised query).
        """
        athena = boto3.client('athena', region_name=self._region)
        query = self._PREFETCH_QUERY.format(
            stage=self._stage,          # shape-validated; safe to interpolate
        )

        # Lower bound: start_date - _BOOKING_LOOKBACK_DAYS
        lb_date = (
            datetime.date.fromisoformat(start_date)
            - datetime.timedelta(days=_BOOKING_LOOKBACK_DAYS)
        ).isoformat()

        resp = athena.start_query_execution(
            QueryString=query,
            QueryExecutionContext={
                'Database': f'adp_{self._stage}_fleet_rebalance',
            },
            WorkGroup=self._workgroup,
            ResultConfiguration={
                'OutputLocation': self._results_location,
            },
            ExecutionParameters=_athena_string_params(
                [fleet_id], [lb_date, end_date, start_date]),
        )
        execution_id = resp['QueryExecutionId']

        # Poll for completion
        while True:
            status = athena.get_query_execution(
                QueryExecutionId=execution_id
            )['QueryExecution']['Status']['State']
            if status in ('SUCCEEDED', 'FAILED', 'CANCELLED'):
                break
            time.sleep(0.5)

        if status != 'SUCCEEDED':
            raise RuntimeError(
                f"Athena booking prefetch {execution_id} ended with state={status}"
            )

        # Page GetQueryResults to exhaustion
        rows: list[dict] = []
        columns: list[str] | None = None
        next_token: str | None = None

        while True:
            kwargs: dict[str, Any] = {
                'QueryExecutionId': execution_id,
                'MaxResults': 1000,
            }
            if next_token:
                kwargs['NextToken'] = next_token

            page = athena.get_query_results(**kwargs)
            rs = page.get('ResultSet', {})

            if columns is None:
                columns = [
                    c['Label']
                    for c in rs.get('ResultSetMetadata', {}).get('ColumnInfo', [])
                ]

            for row in rs.get('Rows', []):
                data = [d.get('VarCharValue', '') for d in row.get('Data', [])]
                if columns and data and data[0] == columns[0]:
                    continue
                if columns:
                    rows.append(dict(zip(columns, data)))

            next_token = page.get('NextToken')
            if not next_token:
                break

        self._rows = rows
        self._by_vin, self._by_start_date = _index_bookings(rows)
        self._prefetched = True

    # ── Per-VIN lookup (answered from cache after prefetch) ───────────────────

    def get_bookings_for_vin(self, vin: str, start_date: str, end_date: str) -> list:
        """Return bookings for *vin* overlapping [start_date, end_date]."""
        if not self._prefetched:
            raise RuntimeError(
                "AthenaBookingSource.prefetch() must be called before "
                "get_bookings_for_vin() to avoid one Athena query per VIN."
            )
        result = []
        for b in self._by_vin.get(vin, ()):
            b_start = (b.get('start_at') or '')[:10]
            b_end = (b.get('end_at') or '')[:10]
            if b_end >= start_date and b_start <= end_date:
                result.append(b)
        return result

    def get_bookings_for_date(self, date: str) -> list:
        """All rows (any VIN/null) whose start_at date equals *date*.

        Fix-10: needed for is_settled's fleet-wide pending check.
        """
        if not self._prefetched:
            raise RuntimeError(
                "AthenaBookingSource.prefetch() must be called before "
                "get_bookings_for_date()."
            )
        return list(self._by_start_date.get(date, ()))


# ── Injector adapter ──────────────────────────────────────────────────────────


def _get_injector_module():
    """Import enhanced_historical_data_injector, adding its path if needed."""
    if _SIM_PATH not in sys.path:
        sys.path.insert(0, _SIM_PATH)
    import enhanced_historical_data_injector as _inj  # noqa: PLC0415
    return _inj


def _make_adapter_class(inj_mod):
    """Return a _BackfillAdapter class that extends EnhancedHistoricalDataInjector.

    Created at call-time so the injector module is only required when the adapter
    is actually used (not at import time of this module).
    """

    class _BackfillAdapter(inj_mod.EnhancedHistoricalDataInjector):
        """Minimal subclass that uses a planned route; never calls AWS.

        ``__init__`` does NOT call ``super().__init__()`` — it only sets the
        attributes that ``generate_enhanced_trip_data`` and
        ``generate_enhanced_safety_events`` read, bypassing all AWS client
        creation, STS calls, Amazon Location set-up, and driver loading.
        """

        def __init__(
            self,
            trip_patterns: dict,
            real_drivers: list,
            planned_route: dict,
        ) -> None:
            # Intentionally bypass super().__init__()
            self.trip_patterns = trip_patterns
            self.real_drivers = real_drivers
            self._planned_route = planned_route
            # Attributes read by the injector generators
            self.safety_event_probability = 0.05
            self.profile_name = None
            self.region = 'us-west-2'
            self.use_location_services_env = False
            self.num_fleets = 1
            self.vehicles_per_fleet = 1
            self.maintenance_frequency = 30

        # ── Override Amazon Location paths ────────────────────────────────────

        def _generate_realistic_coordinates(self, city, pattern_type):
            """Return (start, end) from the planned route — no AWS call.

            Library points are [lon, lat]; the injector's route-assembly
            reads startLocation.latitude = coords[0], so we must return
            (lat, lon) = (pts[0][1], pts[0][0]).  Fix-8: swap order.
            """
            pts = self._planned_route.get('points', [[0.0, 0.0], [0.1, 0.1]])
            start = (float(pts[0][1]), float(pts[0][0]))   # (lat, lon)
            end = (float(pts[-1][1]), float(pts[-1][0]))   # (lat, lon)
            return start, end

        def _calculate_real_route(self, start, end, *args, **kwargs):
            """Return the planned library route — no Amazon Location API call.

            The route came from Amazon Location once, at library build time
            (task 5.1), so ``real_route`` is True; its duration is the plan's
            (route miles / the duty cycle's ``avg_speed_mph``).
            """
            planned = self._planned_route
            if not planned.get('points') or 'duration_seconds' not in planned:
                raise ValueError("planned route needs points and duration_seconds")
            name = str(planned.get('name') or 'Depot')
            return {
                'distance_miles': float(planned['distance_miles']),
                'duration_seconds': float(planned['duration_seconds']),
                'geometry': [list(p) for p in planned['points']],
                'start_address': name,
                'end_address': name,
                'real_route': True,
            }

        def _generate_location_services_route(self, *args, **kwargs):
            return self._calculate_real_route(None, None)

    return _BackfillAdapter


# Populate _BackfillAdapter at module load time (the injector module's top-level
# code does not call AWS; only its __init__ does).
try:
    _BackfillAdapter = _make_adapter_class(_get_injector_module())
except Exception:  # pragma: no cover — only if injector module itself is missing
    _BackfillAdapter = None  # type: ignore[assignment]


def _get_adapter_class():
    return _BackfillAdapter


def _make_event_catalog_stub():
    """Return a minimal event_catalog_loader stub: no DynamoDB, no AWS calls."""
    import types as _types

    class _Loader:
        def load_event_catalog(self) -> list:
            return []

        def map_simulator_event(self, event_type: str):
            return None  # injector falls back to its inline default

    mod = _types.SimpleNamespace()
    mod.get_catalog_loader = lambda profile_name=None, region=None: _Loader()
    return mod


@contextlib.contextmanager
def _adapter_context(seed_str: str, frozen_now: datetime.datetime, planned_route: dict):
    """Swap injector module globals for one trip-generator call, restore in finally.

    Replaces:
      * ``enhanced_historical_data_injector.random``   → seeded ``random.Random``
      * ``enhanced_historical_data_injector.datetime`` → frozen-now subclass
      * ``sys.modules['event_catalog_loader']``        → static stub (no AWS)
    Silences stdout during the call.

    Yields the seeded ``random.Random`` instance.
    """
    inj_mod = _get_injector_module()

    seed_int = int(hashlib.sha256(seed_str.encode()).hexdigest(), 16)
    rng = _random_mod.Random(seed_int)

    _frozen = frozen_now

    class _FrozenDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            if tz is not None:
                return _frozen.astimezone(tz)
            return _frozen.replace(tzinfo=None)

    # Save originals
    saved_random = inj_mod.random
    saved_datetime = getattr(inj_mod, 'datetime', None)
    old_stdout = sys.stdout
    _catalog_key = 'event_catalog_loader'
    saved_catalog = sys.modules.get(_catalog_key)

    try:
        inj_mod.random = rng  # type: ignore[attr-defined]
        if saved_datetime is not None:
            inj_mod.datetime = _FrozenDatetime  # type: ignore[attr-defined]
        sys.modules[_catalog_key] = _make_event_catalog_stub()  # type: ignore[assignment]
        sys.stdout = io.StringIO()
        yield rng
    finally:
        inj_mod.random = saved_random  # type: ignore[attr-defined]
        if saved_datetime is not None:
            inj_mod.datetime = saved_datetime  # type: ignore[attr-defined]
        if saved_catalog is None:
            sys.modules.pop(_catalog_key, None)
        else:
            sys.modules[_catalog_key] = saved_catalog
        sys.stdout = old_stdout


# ── Trip-pattern helper (no AWS) ──────────────────────────────────────────────


def _standard_trip_patterns() -> dict:
    """Return the injector's trip pattern map as a pure-Python dict.

    Mirrors EnhancedHistoricalDataInjector._define_trip_patterns so the adapter
    can construct an instance without calling the real __init__.
    """
    return {
        'delivery': {
            'days': ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday'],
            'frequency': 4,
            'peak_hours': [(7, 19)],
            'duration_factor': 1.0,
        },
        'service': {
            'days': ['monday', 'tuesday', 'wednesday', 'thursday', 'friday'],
            'frequency': 3,
            'peak_hours': [(8, 17)],
            'duration_factor': 1.0,
        },
        'commuter': {
            'days': ['monday', 'tuesday', 'wednesday', 'thursday', 'friday'],
            'frequency': 3,
            'peak_hours': [(6, 18)],
            'duration_factor': 1.0,
        },
        'rental': {
            'days': ['monday', 'tuesday', 'wednesday', 'thursday', 'friday',
                     'saturday', 'sunday'],
            'frequency': 2,
            'peak_hours': [(8, 22)],
            'duration_factor': 1.0,
        },
        'emergency': {
            'days': ['monday', 'tuesday', 'wednesday', 'thursday', 'friday'],
            'frequency': 3,
            'peak_hours': [(8, 17)],
            'duration_factor': 0.8,
        },
        'construction': {
            'days': ['monday', 'tuesday', 'wednesday', 'thursday', 'friday'],
            'frequency': 2,
            'peak_hours': [(7, 16)],
            'duration_factor': 1.2,
        },
    }


# ── Schedule helpers ──────────────────────────────────────────────────────────


def _is_driving_day(fleet_duty: dict, day: datetime.date) -> bool:
    """Return True if *day* is a scheduled driving day for *fleet_duty*."""
    if 'weekdays' in fleet_duty:
        return day.weekday() in fleet_duty['weekdays']
    if 'days_per_week' in fleet_duty:
        return day.weekday() < int(fleet_duty['days_per_week'])
    return True


def _slot_start_time(
    day: datetime.date,
    slot: int,
    n_slots: int,
    operating_hours: list,
    tz: Any,
) -> datetime.datetime:
    """Deterministic start time for trip slot *slot* of *day*.

    Slots are equally spaced within the ``operating_hours`` [start, end) window.
    """
    op_start, op_end = int(operating_hours[0]), int(operating_hours[1])
    window_s = (op_end - op_start) * 3600
    slot_s = window_s / max(n_slots, 1)
    offset_s = int(op_start * 3600 + slot * slot_s + slot_s / 2)
    local_midnight = datetime.datetime(day.year, day.month, day.day, tzinfo=tz)
    return local_midnight + datetime.timedelta(seconds=offset_s)


class BadTimezone(ValueError):
    """A location's (or the duty cycle's) IANA zone does not resolve."""


def _resolve_tz(name: str):
    """Return the tzinfo for the IANA zone *name*; raise :exc:`BadTimezone` if it does not resolve.

    Fail closed (review cycle 1 W7). A misspelled zone, or a runtime with no tz
    database, would otherwise shift every trip of the location by hours with no
    signal, and a re-run elsewhere would compute other start times and so other
    trip ids (I5). The vehicle fails instead; the Lambda asset bundles a pinned
    ``tzdata`` so zones resolve there.
    """
    import zoneinfo  # noqa: PLC0415
    try:
        return zoneinfo.ZoneInfo(str(name))
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, TypeError, OSError) as exc:
        raise BadTimezone(f'time zone {name!r} does not resolve: {exc}') from exc


# ── build_trips_for_vehicle ───────────────────────────────────────────────────

# Injector fields that must be present on each trip produced via the generators.
_INJECTOR_TRIP_FIELDS = frozenset({
    'routeGeometry', 'route', 'startLocation', 'endLocation',
    'averageSpeed', 'attributes',
})

# Maximum re-draw attempts when the injector's 80%-skip gate produces empty results.
_MAX_TRIP_DRAW_ATTEMPTS = 20
_MAX_EVENT_DRAW_ATTEMPTS = 20


def _build_vehicle_inj_dict(vehicle: dict, fleet_id: str) -> dict:
    """Shape a CMS vehicle row into the dict that generate_enhanced_trip_data reads."""
    injector_type = _FLEET_TO_INJECTOR_TYPE.get(fleet_id, 'delivery')
    return {
        'vehicleId': vehicle['vehicleId'],
        'vin': vehicle.get('vin', vehicle['vehicleId']),
        'fleetId': fleet_id,
        'status': 'active',
        'attributes': {
            'fleetType': injector_type,
            'operationalCity': vehicle.get('locationCity', 'Chicago'),
        },
    }


def build_trips_for_vehicle(
    vehicle: dict,
    fleet_type: str,
    day_count: int = 1,
    driver_rows: dict | None = None,
    bookings: list | None = None,
    run_date: str | None = None,
    *,
    library: dict,
    locations: dict,
) -> list:
    """Thin wrapper: ``plan_writes_for_vehicle`` filtered to ``kind == 'trip'``.

    Maps *bookings* to :class:`StaticBookingSource`; the vehicle's
    ``assignedDriverId`` is used directly by the planner.  *driver_rows* is
    accepted for API compatibility but unused (the planner reads
    ``assignedDriverId`` from the vehicle row).

    Parameters
    ----------
    vehicle:
        Vehicle row with at least ``vehicleId``, ``fleetId``, ``locationId``
        and ``in_service_date``/``purchaseDate``.  Non-rental vehicles also
        need ``assignedDriverId``.
    fleet_type:
        ``'rental'`` or ``'depot'`` — controls whether a booking source is
        created from *bookings*.
    day_count:
        Number of days to generate trips for (mapped to ``window_days``).
    driver_rows:
        ``{driverId: row}`` — accepted for API compatibility; unused.
    bookings:
        Fulfilled booking dicts for rental vehicles.  Wrapped in
        :class:`StaticBookingSource`; ignored for non-rental.
    run_date:
        ISO date string; defaults to today.
    library:
        Route library dict (see :mod:`_lib.route_library`).
    locations:
        ``{locationId: row}`` map; each row must carry ``metro``,
        ``timeZone``, ``latitude``, ``longitude``, and ``name``.

    Returns
    -------
    list[dict]
        Items with ``kind`` ``'trip'`` or ``'safety_event'``, in plan order.
    """
    is_rental = fleet_type == 'rental'
    booking_source: 'BookingSource | None' = (
        StaticBookingSource(bookings or []) if is_rental else None
    )
    if run_date is None:
        run_date = datetime.date.today().isoformat()
    result = plan_writes_for_vehicle(
        vehicle=vehicle,
        run_date=run_date,
        window_days=day_count,
        library=library,
        locations=locations,
        booking_source=booking_source,
    )
    return [item for item in result if item.get('kind') in ('trip', 'safety_event')]


# ── plan_writes_for_vehicle ───────────────────────────────────────────────────


def _contiguous_ranges(
    dates: list[datetime.date],
) -> list[tuple[datetime.date, datetime.date]]:
    """Split a sorted list of dates into (first, last) contiguous-day ranges."""
    if not dates:
        return []
    ranges: list[tuple[datetime.date, datetime.date]] = []
    start = dates[0]
    prev = dates[0]
    for d in dates[1:]:
        if d != prev + datetime.timedelta(days=1):
            ranges.append((start, prev))
            start = d
        prev = d
    ranges.append((start, prev))
    return ranges


class RouteMismatch(AssertionError):
    """A sampled route does not belong to the vehicle's own location and metro."""


_UTC = datetime.timezone.utc


def _driving_sources() -> frozenset:
    """Coverage sources that cover ``driving`` (from the byte-pinned table)."""
    return frozenset(s for s, kinds in _record_coverage().KINDS_BY_SOURCE.items()
                     if 'driving' in kinds)


def _record_coverage():
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from _lib import record_coverage as _rc  # noqa: PLC0415
    return _rc


def _route_library():
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from _lib import route_library as _rl  # noqa: PLC0415
    return _rl


def _trip_units():
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    import trip_units as _tu  # noqa: PLC0415
    return _tu


def _to_storage_units(trip: dict, event: dict | None) -> None:
    """Store a planned trip (and its event) in km and km/h, in place.

    Review cycle 3 C1. The plan thinks in miles and mph (the duty cycle, the
    route library, the injector), but CMS trips store km and km/h, as Flink's
    TripProcessor writes them, and ADP's MERGE reads an unstamped row as km
    (``deployment/scripts/trip_units.py``). Unconverted, every covered day would
    show 1/1.609 of its miles. Called after the event is drawn (the generator
    reads the trip's mph ``maxSpeed``).
    """
    tu = _trip_units()
    for f in ('distance', 'totalDistance'):
        if trip.get(f) is not None:
            trip[f] = _dec(tu.mi_to_km(float(trip[f])), 3)
    for f in ('averageSpeed', 'maxSpeed'):
        if trip.get(f) is not None:
            trip[f] = _dec(tu.mph_to_kmh(float(trip[f])), 1)
    trip[tu.DISTANCE_UNIT_ATTR] = tu.DISTANCE_UNIT_KM
    if event is not None:
        if event.get('speed') is not None:
            event['speed'] = _dec(tu.mph_to_kmh(float(event['speed'])), 1)
        sv = event.get('signal_values')
        if isinstance(sv, dict) and sv.get('speed') is not None:
            sv['speed'] = _dec(tu.mph_to_kmh(float(sv['speed'])), 1)


def _parse_ts(value: Any) -> datetime.datetime:
    """Parse an Athena/ISO timestamp string to an aware UTC datetime.

    Athena returns ``YYYY-MM-DD HH:MM:SS[.fff]`` with no zone; ADP writes UTC.
    """
    text = str(value).strip().replace('Z', '+00:00')
    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_UTC)
    return dt.astimezone(_UTC)


def _utc_day_bounds(day: datetime.date) -> tuple[datetime.datetime, datetime.datetime]:
    start = datetime.datetime(day.year, day.month, day.day, tzinfo=_UTC)
    return start, start + datetime.timedelta(days=1)


def _duty_window_utc(day: datetime.date, operating_hours: list, tz: Any
                     ) -> tuple[datetime.datetime, datetime.datetime] | None:
    """The local duty window of local date *day*, clipped to the UTC day *day*.

    Group 4 decision 5: trips sit inside the fleet's local window clipped to the
    UTC day, so a trip's UTC date is the day it is planned (and covered) for.
    Returns ``None`` when the clipped window is empty.
    """
    start_h, end_h = int(operating_hours[0]), int(operating_hours[1])
    local_start = datetime.datetime(day.year, day.month, day.day, tzinfo=tz) \
        + datetime.timedelta(hours=start_h)
    local_end = datetime.datetime(day.year, day.month, day.day, tzinfo=tz) \
        + datetime.timedelta(hours=end_h)
    day_start, day_end = _utc_day_bounds(day)
    ws = max(local_start.astimezone(_UTC), day_start)
    we = min(local_end.astimezone(_UTC), day_end)
    if we <= ws:
        return None
    return ws, we


def _place_in_window(ws: datetime.datetime, we: datetime.datetime, n: int,
                     duration_s: list[float]) -> list[datetime.datetime | None]:
    """Start times for *n* trips in equal slots of [ws, we); ``None`` if one does not fit.

    Trip *k* is centred in slot *k*; a trip longer than its slot does not fit
    (it would overlap the next trip or leave the window) and is dropped.
    """
    slot = (we - ws).total_seconds() / max(n, 1)
    starts: list[datetime.datetime | None] = []
    for k in range(n):
        dur = duration_s[k]
        if dur > slot:
            starts.append(None)
            continue
        offset = k * slot + (slot - dur) / 2.0
        starts.append(ws + datetime.timedelta(seconds=int(offset)))
    return starts


def _booked_segments(day_bookings: list, day: datetime.date
                     ) -> list[tuple[datetime.datetime, datetime.datetime, str]]:
    """Fulfilled bookings of one VIN clipped to the UTC day, in start order.

    Each segment is ``(start, end, location_id)``: a rental trip happens at the
    booking's own location (U4; review cycle 1 W3), which is where ADP's
    generator puts it too, not at the vehicle row's current location.
    """
    day_start, day_end = _utc_day_bounds(day)
    segments = []
    for b in day_bookings:
        if b.get('outcome') != 'fulfilled':
            continue
        s = max(_parse_ts(b['start_at']), day_start)
        e = min(_parse_ts(b['end_at']), day_end)
        if e > s:
            segments.append((s, e, str(b.get('location_id') or '')))
    return sorted(segments)


def _rental_trip_count(segments: list, trips_per_day: int, window_h: float) -> int:
    """Group 4 decision 8: max(segments, round(trips_per_day x min(1, booked h / window h)))."""
    booked_h = sum((seg[1] - seg[0]).total_seconds() for seg in segments) / 3600.0
    return max(len(segments), round(trips_per_day * min(1.0, booked_h / window_h)))


def rental_drives_on_day(vehicle_id: str, day: str, days_per_week: float) -> bool:
    """Whether a booked rental vehicle drives on UTC day *day* (``YYYY-MM-DD``).

    Stage 2 task 5.5, the user's answer (a) of 2026-10-17: bookings cover a rental vehicle
    on ~92% of UTC days, so driving every booked day put the fleet's driving-day share at
    100% against the duty cycle's 5/7 and the generated history's 73.8%. A booked day
    drives iff ``sha256("rental-drive-day|<vehicleId>|<day>")[:8] / 2**64 < days_per_week / 7``.

    The key holds no writer or plan version, so the backfill, the daily top-up and the
    live planner (``services/simulation/live_tier/planner.py`` ``_rental_drives_on_day``,
    pinned equal by a parity test) agree on every day, and a re-run plans the same days.
    Raises :exc:`ValueError` unless ``0 < days_per_week <= 7``.
    """
    share = float(days_per_week) / 7.0
    if not 0.0 < share <= 1.0:
        raise ValueError(f'rental days_per_week must be in (0, 7], got {days_per_week!r}')
    h = hashlib.sha256(f'rental-drive-day|{vehicle_id}|{day}'.encode()).digest()
    return int.from_bytes(h[:8], 'big') / float(1 << 64) < share


def _split_across_segments(n: int, segments: list) -> list[int]:
    """Trips per segment: one each, the rest by length (largest remainder, ties by order)."""
    k = len(segments)
    counts = [1] * k
    extra = n - k
    if extra <= 0:
        return counts
    lengths = [(seg[1] - seg[0]).total_seconds() for seg in segments]
    total = sum(lengths)
    quotas = [extra * L / total for L in lengths]
    base = [int(q) for q in quotas]
    rem = extra - sum(base)
    order = sorted(range(k), key=lambda i: (-(quotas[i] - base[i]), i))
    for i in order[:rem]:
        base[i] += 1
    return [c + b for c, b in zip(counts, base)]


def _covered_elsewhere(day: datetime.date, intervals: list, vehicle_id: str,
                       writer_version: str = WRITER_VERSION) -> bool:
    """True if *day* sits inside a driving-covering interval this run must not write.

    Every interval but this writer's own at *writer_version*: a live interval,
    another writer's, and this writer's at another version (other inputs, W6).
    """
    for it in intervals:
        source = str(it.get('coverageKey', '')).split('#', 1)[0]
        if source not in _driving_sources():
            continue
        start = datetime.date.fromisoformat(it['fromDate'])
        until = datetime.date.fromisoformat(it['untilDate']) if it.get('untilDate') else None
        if day >= start and (until is None or day < until):
            if source == 'backfill' and it.get('writerVersion') == writer_version \
                    and it.get('writer') == WRITER:
                # This writer's own interval: its days are rewritten, not skipped.
                continue
            return True
    return False


def _own_interval_covering(day: datetime.date, intervals: list,
                           writer_version: str = WRITER_VERSION) -> dict | None:
    for it in intervals:
        if not str(it.get('coverageKey', '')).startswith('backfill#'):
            continue
        if it.get('writer') != WRITER or it.get('writerVersion') != writer_version:
            continue
        start = datetime.date.fromisoformat(it['fromDate'])
        until = datetime.date.fromisoformat(it['untilDate']) if it.get('untilDate') else None
        if day >= start and (until is None or day < until):
            return it
    return None


def _coverage_actions(ranges: list, intervals: list, vehicle_id: str,
                      writer_version: str = WRITER_VERSION) -> list[dict]:
    """One coverage action per contiguous range: exists, extend or put.

    * every day already inside this writer's own interval: ``exists`` (re-run);
    * a range that starts where one of this writer's intervals ends: ``extend``;
    * otherwise ``put`` a new ``backfill`` interval ``[first, last + 1)``.
    A range partly inside an own interval is split at that interval's end.
    "Own" means this writer at *writer_version*; every action carries it.
    """
    actions: list[dict] = []
    for first, last in ranges:
        day = first
        while day <= last:
            own = _own_interval_covering(day, intervals, writer_version)
            if own is not None:
                until = (datetime.date.fromisoformat(own['untilDate'])
                         if own.get('untilDate') else last + datetime.timedelta(days=1))
                end = min(until, last + datetime.timedelta(days=1))
                actions.append({'kind': 'coverage', 'action': 'exists', 'source': 'backfill',
                                'vehicleId': vehicle_id, 'fromDate': own['fromDate'],
                                'untilDate': own.get('untilDate'),
                                'writerVersion': writer_version,
                                'covers': [day.isoformat(), end.isoformat()]})
                day = end
                continue
            seg_end = last + datetime.timedelta(days=1)
            # stop this segment where a later own interval starts
            d = day
            while d < seg_end and _own_interval_covering(d, intervals, writer_version) is None:
                d += datetime.timedelta(days=1)
            seg_end = d
            adjoining = next(
                (it for it in intervals
                 if str(it.get('coverageKey', '')).startswith('backfill#')
                 and it.get('writer') == WRITER and it.get('writerVersion') == writer_version
                 and it.get('untilDate') == day.isoformat()),
                None)
            if adjoining is not None:
                actions.append({'kind': 'coverage', 'action': 'extend', 'source': 'backfill',
                                'vehicleId': vehicle_id, 'fromDate': adjoining['fromDate'],
                                'oldUntil': day.isoformat(), 'untilDate': seg_end.isoformat(),
                                'writerVersion': writer_version,
                                'covers': [day.isoformat(), seg_end.isoformat()]})
            else:
                actions.append({'kind': 'coverage', 'action': 'put', 'source': 'backfill',
                                'vehicleId': vehicle_id, 'fromDate': day.isoformat(),
                                'untilDate': seg_end.isoformat(),
                                'writerVersion': writer_version,
                                'covers': [day.isoformat(), seg_end.isoformat()]})
            day = seg_end
    return actions


def _bump(stats: dict | None, key: str, n: int = 1) -> None:
    if stats is not None:
        stats[key] = stats.get(key, 0) + n


def _dec(value: float, places: int = 2) -> Decimal:
    return Decimal(str(round(float(value), places)))


def _generate_trip(adapter_cls, trip_patterns: dict, vehicle_inj: dict,
                   planned_route: dict, seed_base: str, start_utc: datetime.datetime) -> dict:
    """One trip from the real ``generate_enhanced_trip_data`` (bounded re-draw)."""
    frozen_now = start_utc + datetime.timedelta(days=1)
    for attempt in range(_MAX_TRIP_DRAW_ATTEMPTS):
        adapter = adapter_cls(trip_patterns=trip_patterns, real_drivers=[],
                              planned_route=planned_route)
        with _adapter_context(f"{seed_base}:{attempt}", frozen_now=frozen_now,
                              planned_route=planned_route):
            raw = adapter.generate_enhanced_trip_data(vehicles=[vehicle_inj], days=1)
        if raw:
            return dict(raw[0])
    raise RuntimeError(f"injector produced no trip in {_MAX_TRIP_DRAW_ATTEMPTS} draws: {seed_base}")


def _retime_trip(trip: dict, *, trip_id: str, vehicle: dict, start_utc: datetime.datetime,
                 duration_s: float, distance: float, driver_id: str | None,
                 writer_version: str = WRITER_VERSION) -> dict:
    """Overwrite the generator's id, times, fleet and driver with the plan's."""
    end_utc = start_utc + datetime.timedelta(seconds=duration_s)
    start_ms = int(start_utc.timestamp() * 1000)
    trip.update({
        'kind': 'trip',
        'tripId': trip_id,
        'vehicleId': vehicle['vehicleId'],
        'fleetId': vehicle['fleetId'],          # the vehicle row as read (S6)
        'startTime': start_ms,
        'endTime': int(end_utc.timestamp() * 1000),
        'startTimeISO': start_utc.isoformat(),
        'endTimeISO': end_utc.isoformat(),
        'createdAt': start_utc.isoformat(),
        'timestamp': start_ms,
        'duration': _dec(duration_s / 60.0),
        'durationMs': int(duration_s * 1000),
        'distance': _dec(distance),
        'totalDistance': _dec(distance),
        'writer': WRITER,
        'writerVersion': writer_version,
    })
    if driver_id is None:
        trip.pop('driverId', None)
        trip.pop('driverName', None)
    else:
        trip['driverId'] = driver_id
        trip['driverName'] = driver_id
    return trip


def _generate_event(adapter_cls, trip_patterns: dict, trip: dict, planned_route: dict,
                    ordinal: int, driver_id: str | None,
                    writer_version: str = WRITER_VERSION) -> dict | None:
    """One event from the real ``generate_enhanced_safety_events`` (bounded re-draw)."""
    start_utc = datetime.datetime.fromtimestamp(trip['startTime'] / 1000, tz=_UTC)
    frozen_now = start_utc + datetime.timedelta(days=1)
    source = {k: v for k, v in trip.items() if k != 'kind'}
    source.setdefault('driverId', None)       # the generator reads trip['driverId']
    for attempt in range(_MAX_EVENT_DRAW_ATTEMPTS):
        adapter = adapter_cls(trip_patterns=trip_patterns, real_drivers=[],
                              planned_route=planned_route)
        with _adapter_context(f"{trip['tripId']}:event:{attempt}", frozen_now=frozen_now,
                              planned_route=planned_route):
            raw = adapter.generate_enhanced_safety_events([source])
        if raw:
            event = dict(raw[0])
            event.update({
                'kind': 'safety_event',
                'eventId': build_event_id(vehicle_id=trip['vehicleId'],
                                          event_time=int(event['timestamp']),
                                          ordinal=ordinal, writer_version=writer_version),
                'vehicleId': trip['vehicleId'],
                'tripId': trip['tripId'],
                'fleetId': trip['fleetId'],
                'writer': WRITER,
                'writerVersion': writer_version,
            })
            if driver_id is None:
                event.pop('driverId', None)
                event.pop('driverName', None)
            else:
                event['driverId'] = driver_id
            return event
    return None


def plan_writes_for_vehicle(
    vehicle: dict,
    run_date: str,
    window_days: int = 90,
    *,
    library: dict | None = None,
    locations: dict | None = None,
    booking_source: 'BookingSource | None' = None,
    existing_trips: list | None = None,
    existing_intervals: list | None = None,
    day_range: tuple[str, str] | None = None,
    stats: dict | None = None,
    duty: dict | None = None,
    writer_version: str = WRITER_VERSION,
) -> list:
    """The ordered write plan for one vehicle; no AWS call, no write.

    Order (D7, R4): for each contiguous range of covered days, its coverage
    action first, then that range's trips (each followed by its safety event,
    if any); one ``vehicle_update`` (last trip end position) at the very end.

    Days: ``[run_date - window_days, run_date)`` (or *day_range*, ``[from, until)``,
    for the top-up), minus days before the vehicle is in service, days inside
    another driving source's interval (I4), days holding a trip by another
    writer or another version of this one, and, for rental, unsettled days and
    days with a fulfilled booking at a location the run does not know.
    Non-driving days and settled days without a booking stay covered: their
    plan is empty, and so is the generated history ADP would use instead.

    Rental trips are placed inside each fulfilled booking and drawn from that
    booking's location's routes (U4, review cycle 1 W3); depot trips from the
    vehicle's own location. A booked rental day drives only if
    :func:`rental_drives_on_day` admits it (task 5.5 (a): a days_per_week / 7 share);
    a booked day it skips is an empty, covered day. *duty* is the duty cycle loaded once per run (W1);
    *writer_version* is :func:`writer_version_for` the run's inputs (W6).

    Returns ``[]`` (and counts the reason in *stats*) for a vehicle that is not
    in service, is in no duty-cycle fleet, has no location in *locations* and
    *library*, or (non-rental) has no assigned driver. A rental vehicle needs a
    *booking_source*; without one it is refused, never given duty-cycle trips (U4).
    Raises :exc:`BadTimezone` if its location's zone does not resolve (W7).
    """
    if library is None or locations is None:
        raise ValueError("plan_writes_for_vehicle needs the route library and the locations")
    vehicle_id = vehicle['vehicleId']
    fleet_id = vehicle.get('fleetId') or ''
    if should_skip_vehicle(vehicle, run_date):
        _bump(stats, 'not_in_service')
        return []
    if duty is None:
        duty = load_duty_cycle()
    if fleet_id == 'default' or fleet_id not in duty:
        _bump(stats, 'no_duty_cycle')
        return []
    fleet_duty = duty[fleet_id]
    is_rental = fleet_id == _RENTAL_FLEET_ID
    if is_rental and booking_source is None:
        raise ValueError(f"rental vehicle {vehicle_id}: a booking source is required (U4)")
    rental_dpw = fleet_duty.get('days_per_week') if is_rental else None
    if is_rental and rental_dpw is None:
        raise ValueError(f"rental vehicle {vehicle_id}: the duty-cycle row has no days_per_week, "
                         "which the drive-day draw needs (task 5.5 (a))")
    driver_id = None if is_rental else (vehicle.get('assignedDriverId') or None)
    if not is_rental and driver_id is None:
        _bump(stats, 'no_driver')
        return []
    rental_members = list(vehicle.get('rentalMembers') or []) if is_rental else []
    if is_rental and not rental_members:
        # No member rows for this car yet: its trips stay driverless, counted.
        _bump(stats, 'rental_no_members')
    location_id = vehicle.get('locationId')
    location = locations.get(location_id) if location_id else None
    if location is None or location_id not in library.get('routes', {}):
        _bump(stats, 'no_location')
        return []
    tz = _resolve_tz(location.get('timeZone') or fleet_duty.get('timezone') or 'UTC')

    run = datetime.date.fromisoformat(run_date)
    if day_range is not None:
        first_day = datetime.date.fromisoformat(day_range[0])
        until_day = datetime.date.fromisoformat(day_range[1])
    else:
        first_day = run - datetime.timedelta(days=window_days)
        until_day = run
    in_service = datetime.date.fromisoformat(
        str(vehicle.get('in_service_date') or vehicle.get('purchaseDate'))[:10])
    intervals = existing_intervals or []
    vin = vehicle.get('vin') or vehicle_id

    other_writer_days: set[str] = set()
    for t in existing_trips or []:
        if t.get('writer') != WRITER or t.get('writerVersion') != writer_version:
            other_writer_days.add(
                datetime.datetime.fromtimestamp(int(t['startTime']) / 1000, tz=_UTC)
                .date().isoformat())

    def _known_location(loc_id: str) -> bool:
        return bool(loc_id) and loc_id in locations and loc_id in library.get('routes', {})

    # This writer's trips at this version already there, per UTC day.
    own_by_day: dict[str, set] = {}
    for t in existing_trips or []:
        if t.get('writer') == WRITER and t.get('writerVersion') == writer_version:
            own_by_day.setdefault(
                datetime.datetime.fromtimestamp(int(t['startTime']) / 1000, tz=_UTC)
                .date().isoformat(), set()).add(t.get('tripId'))

    rl = _route_library()
    trips_per_day = int(fleet_duty['trips_per_day'])
    miles_per_trip = float(fleet_duty['miles_per_trip'])
    avg_speed = float(fleet_duty['avg_speed_mph'])
    rate = float(fleet_duty['safety_event_rate'])
    hours = fleet_duty['operating_hours']
    window_h = float(int(hours[1]) - int(hours[0]))

    def _day_schedule(d: datetime.date, ds: str) -> tuple[list[dict], int]:
        """The day's trips without generating them: ``(entries, trips expected)``.

        Each entry: start, route, miles, duration, ordinal, location and trip id.
        Depot trips take their route's miles. A rental segment carries
        ``trips_per_day x miles_per_trip x min(1, segment hours / window hours)``
        miles split evenly over its trips, the rule ADP's generator uses for
        booked days (fleet_ops_history ``_booking_trips``), so a covered rental
        day carries the miles a generated one does and every trip fits its
        booking (review cycle 2 W2). The route still comes from the booking's
        location (W3): its geometry starts and ends there.
        """
        if is_rental:
            segments = _booked_segments(booking_source.fulfilled_for_day(vin, ds), d)
            if not segments:
                return [], 0
            if not rental_drives_on_day(vehicle_id, ds, rental_dpw):
                # A booked day the drive-day draw skips (5.5 (a)): planned empty, so covered.
                _bump(stats, 'days_rental_not_drawn')
                return [], 0
            n_total = _rental_trip_count(segments, trips_per_day, window_h)
            slots = [((s, e), n, seg_loc) for (s, e, seg_loc), n
                     in zip(segments, _split_across_segments(n_total, segments))]
        else:
            if not _is_driving_day(fleet_duty, d):
                return [], 0
            window = _duty_window_utc(d, hours, tz)
            if window is None:
                return [], 0
            slots = [(window, trips_per_day, location_id)]
        entries: list[dict] = []
        expected = 0
        ordinal = 0
        for (ws, we), n, slot_loc in slots:
            expected += n
            slot_location = locations[slot_loc]
            routes = []
            for k in range(n):
                route = rl.sample(library, slot_loc, f"{vehicle_id}:{ds}:{ordinal + k}")
                if route.get('location_id') != slot_loc \
                        or route.get('metro') != slot_location.get('metro'):
                    raise RouteMismatch(
                        f"{vehicle_id}: route from {route.get('location_id')}/"
                        f"{route.get('metro')} for location {slot_loc}/"
                        f"{slot_location.get('metro')}")
                routes.append(route)
            if is_rental:
                seg_h = (we - ws).total_seconds() / 3600.0
                seg_miles = trips_per_day * miles_per_trip * min(1.0, seg_h / window_h)
                miles = [seg_miles / n] * n
            else:
                miles = [float(r['distance_miles']) for r in routes]
            durations = [m / avg_speed * 3600 for m in miles]
            for k, start in enumerate(_place_in_window(ws, we, n, durations)):
                if start is None:
                    _bump(stats, 'trips_dropped_no_fit')
                    continue
                entries.append({
                    'start': start, 'route': routes[k], 'miles': miles[k],
                    'duration_s': durations[k], 'ordinal': ordinal + k, 'loc': slot_loc,
                    'trip_id': build_trip_id(vehicle_id=vehicle_id,
                                             start_time=int(start.timestamp() * 1000),
                                             ordinal=ordinal + k,
                                             writer_version=writer_version)})
            ordinal += n
        return entries, expected

    covered: list[datetime.date] = []
    schedule: dict[str, list[dict]] = {}
    day = max(first_day, in_service)
    while day < until_day:
        ds = day.isoformat()
        if _covered_elsewhere(day, intervals, vehicle_id, writer_version):
            _bump(stats, 'days_covered_elsewhere')
        elif ds in other_writer_days:
            _bump(stats, 'days_other_writer')
        elif is_rental and not booking_source.is_settled(vin, ds):
            _bump(stats, 'days_unsettled')
        elif is_rental and not all(
                _known_location(str(b.get('location_id') or ''))
                for b in booking_source.fulfilled_for_day(vin, ds)):
            # A booking at a location the run cannot place trips at: never cover
            # a day it could not plan (the user's 2026-10-09 rule).
            _bump(stats, 'days_unknown_booking_location')
        else:
            entries, expected = _day_schedule(day, ds)
            present = own_by_day.get(ds, set())
            if present - {e['trip_id'] for e in entries}:
                # Review cycle 2 C1: re-plan to heal, never to replace. The day holds this
                # writer's rows from other inputs (a moved location, a corrected zone, other
                # bookings): writing today's plan would add a second set. Its rows stay as
                # they are; inside own coverage the day stays covered, outside it stays out.
                _bump(stats, 'days_inputs_changed')
            elif expected and not entries:
                # Every trip of a driving or booked day dropped: never cover it (R4).
                _bump(stats, 'days_all_trips_dropped')
            else:
                covered.append(day)
                schedule[ds] = entries
        day += datetime.timedelta(days=1)
    if not covered:
        return []

    adapter_cls = _get_adapter_class()
    trip_patterns = _standard_trip_patterns()
    inj_by_location: dict[str, dict] = {}

    def _inj_for(loc_id: str) -> dict:
        # The trip's attributes.city is its location's metro (the per-trip metro record).
        if loc_id not in inj_by_location:
            inj = _build_vehicle_inj_dict(vehicle, fleet_id)
            inj['attributes']['operationalCity'] = locations[loc_id].get('metro')
            inj_by_location[loc_id] = inj
        return inj_by_location[loc_id]

    plan: list[dict] = []
    last_trip: dict | None = None
    for action in _coverage_actions(_contiguous_ranges(covered), intervals, vehicle_id,
                                    writer_version):
        plan.append(action)
        d = datetime.date.fromisoformat(action['covers'][0])
        end = datetime.date.fromisoformat(action['covers'][1])
        while d < end:
            ds = d.isoformat()
            for e in schedule.get(ds, ()):
                slot_loc, start = e['loc'], e['start']
                planned_route = {
                    'points': e['route']['points'],
                    'distance_miles': e['miles'],
                    'duration_seconds': e['duration_s'],
                    'name': locations[slot_loc].get('name', slot_loc),
                }
                trip_id = e['trip_id']
                trip_driver = (rental_member_for_trip(rental_members, trip_id) if is_rental
                               else driver_id)
                trip = _generate_trip(adapter_cls, trip_patterns, _inj_for(slot_loc),
                                      planned_route, f"{vehicle_id}:{ds}:{e['ordinal']}", start)
                trip = _retime_trip(trip, trip_id=trip_id, vehicle=vehicle, start_utc=start,
                                    duration_s=e['duration_s'], distance=e['miles'],
                                    driver_id=trip_driver, writer_version=writer_version)
                plan.append(trip)
                last_trip = trip
                draw = int(hashlib.sha256(
                    f"{trip_id}:safety:{writer_version}".encode()).hexdigest(), 16)
                event = None
                if (draw % 1_000_000) / 1_000_000 < rate:
                    event = _generate_event(adapter_cls, trip_patterns, trip,
                                            planned_route, e['ordinal'], trip_driver,
                                            writer_version=writer_version)
                    if event is not None:
                        trip['safetyEventsCount'] = 1
                        plan.append(event)
                _to_storage_units(trip, event)
            d += datetime.timedelta(days=1)
    if last_trip is not None:
        geometry = last_trip.get('routeGeometry') or []
        end_pt = geometry[-1] if geometry else None
        plan.append({
            'kind': 'vehicle_update',
            'vehicleId': vehicle_id,
            'lastTripId': last_trip['tripId'],
            'lastSeenAt': last_trip['endTimeISO'],
            'lastLatitude': end_pt[1] if end_pt else last_trip['endLocation']['latitude'],
            'lastLongitude': end_pt[0] if end_pt else last_trip['endLocation']['longitude'],
        })
    return plan


# ── Guards (B3) ───────────────────────────────────────────────────────────────


class Refused(Exception):
    """Raised when a pre-condition is not met: wrong stage, account mismatch,
    or a write operation was attempted during a dry run."""


def check_apply_guards(
    *,
    stage: str,
    account_id: str,
    sts_client: Any,
) -> None:
    """Verify apply pre-conditions; raise :exc:`Refused` on any violation.

    * *stage* must be ``'staging'`` (the only accepted value).
    * *account_id* must be a 12-digit string equal to the STS caller's Account.
    """
    if stage != 'staging':
        raise Refused(f"stage must be 'staging', got {stage!r}")
    if not _re.fullmatch(r'\d{12}', str(account_id or '')):
        raise Refused(
            f"account_id must be a 12-digit string, got {account_id!r}"
        )
    actual = sts_client.get_caller_identity()['Account']
    if account_id != actual:
        raise Refused(
            f"account_id {account_id!r} does not match caller identity {actual!r}"
        )


# Operations always allowed in dry-run mode.
_DRY_RUN_ALLOWED_OPS: frozenset = frozenset({
    'Query', 'Scan', 'GetItem', 'BatchGetItem',
    'GetQueryExecution', 'GetQueryResults', 'StartQueryExecution',
    'GetCallerIdentity',
})
# Prefix-based read allowlist (covers Describe*, Get*, List*, BatchGet*).
_DRY_RUN_ALLOWED_PREFIXES: tuple = (
    'Describe', 'Get', 'List', 'BatchGet',
)


def install_dry_run_guard(session) -> None:
    """Install a botocore ``before-call`` handler on *session* that refuses writes.

    Allowed operations: Query, Scan, GetItem, BatchGetItem, Describe*, Get*,
    List*, Athena StartQueryExecution/GetQueryExecution/GetQueryResults, STS
    GetCallerIdentity.  Any other operation raises :exc:`Refused` before the
    request is sent to the network.
    """
    def _guard(model, **_kwargs) -> None:
        name = model.name
        if name in _DRY_RUN_ALLOWED_OPS:
            return
        if name.startswith(_DRY_RUN_ALLOWED_PREFIXES):
            return
        raise Refused(
            f"dry run refused write operation "
            f"{model.service_model.service_name}:{name}"
        )

    session.events.register(
        'before-call.*.*', _guard, unique_id='backfill-dry-run-guard'
    )


# ── DynamoDB deserialiser helper ──────────────────────────────────────────────


def _deser_item(raw: dict) -> dict:
    """Convert a DynamoDB low-level ``{attr: {type: val}}`` item to plain Python."""
    from boto3.dynamodb.types import TypeDeserializer  # noqa: PLC0415
    td = TypeDeserializer()
    return {k: td.deserialize(v) for k, v in raw.items()}


# ── Readers (B3) ──────────────────────────────────────────────────────────────


def read_fleet_vehicles(
    stage: str,
    fleet_id: str,
    ddb_client: Any,
) -> list:
    """All vehicles enrolled in *fleet_id*.

    Step 1: paginated Query on ``cms-{stage}-storage-fleet-enrollment``
    (``PK = FLEET#{fleet_id}``) to collect vehicleIds.
    Step 2: BatchGetItem on ``cms-{stage}-storage-vehicles``; UnprocessedKeys
    retried until exhausted.
    """
    enroll_table = f'cms-{stage}-storage-fleet-enrollment'
    vehicles_table = f'cms-{stage}-storage-vehicles'

    # Step 1 — collect vehicleIds from the enrollment table
    vehicle_ids: list = []
    q_kwargs: dict = {
        'TableName': enroll_table,
        'KeyConditionExpression': 'PK = :pk',
        'ExpressionAttributeValues': {':pk': {'S': f'FLEET#{fleet_id}'}},
        'ProjectionExpression': 'vehicleId',
    }
    while True:
        resp = ddb_client.query(**q_kwargs)
        for item in resp.get('Items', []):
            vid = (item.get('vehicleId') or {}).get('S') or ''
            if vid:
                vehicle_ids.append(vid)
        lek = resp.get('LastEvaluatedKey')
        if not lek:
            break
        q_kwargs['ExclusiveStartKey'] = lek

    if not vehicle_ids:
        return []

    # Step 2 — BatchGetItem in chunks of 100; retry UnprocessedKeys
    vehicles: list = []
    pending = [{'vehicleId': {'S': vid}} for vid in vehicle_ids]
    while pending:
        batch, pending = pending[:100], pending[100:]
        remaining = batch
        while remaining:
            resp = ddb_client.batch_get_item(
                RequestItems={vehicles_table: {'Keys': remaining}}
            )
            for raw in resp.get('Responses', {}).get(vehicles_table, []):
                vehicles.append(_deser_item(raw))
            remaining = (
                resp.get('UnprocessedKeys', {})
                    .get(vehicles_table, {})
                    .get('Keys', [])
            )
    return vehicles


def read_driver_assignments(
    stage: str,
    ddb_client: Any,
) -> dict:
    """Scan all drivers; return ``{vehicleId: driverId}``.

    Projects ``driverId, assignedVehicleId, hireDate``.  When multiple drivers
    point to the same vehicle the one with the latest ``hireDate`` wins.
    The driver row's own ``fleetId`` is never read.
    """
    table = f'cms-{stage}-storage-drivers'
    s_kwargs: dict = {
        'TableName': table,
        'ProjectionExpression': 'driverId, assignedVehicleId, hireDate',
    }
    rows: list = []
    while True:
        resp = ddb_client.scan(**s_kwargs)
        for raw in resp.get('Items', []):
            rows.append(_deser_item(raw))
        lek = resp.get('LastEvaluatedKey')
        if not lek:
            break
        s_kwargs['ExclusiveStartKey'] = lek

    # vehicleId → (driverId, hireDate); keep the latest hireDate
    best: dict = {}  # vehicleId → (driverId, hireDate_str)
    for row in rows:
        vid = str(row.get('assignedVehicleId') or '')
        did = str(row.get('driverId') or '')
        hire = str(row.get('hireDate') or '')
        if not vid or not did:
            continue
        prev = best.get(vid)
        if prev is None or hire > prev[1]:
            best[vid] = (did, hire)
    return {vid: did for vid, (did, _) in best.items()}


def read_rental_members(
    stage: str,
    vehicle_ids: list,
    ddb_client: Any,
) -> dict:
    """``{vehicleId: [member driverId, ...]}`` for the members whose rows exist.

    One projected Scan of the drivers table (the same grant as
    :func:`read_driver_assignments`); a member id belongs to the car whose
    :func:`rental_member_ids` produce it. A car with no member rows, or only some of
    them, maps to ``[]`` (its trips stay driverless, counted as ``rental_no_members``).
    """
    owner = {mid: vid for vid in vehicle_ids for mid in rental_member_ids(vid)}
    s_kwargs: dict = {
        'TableName': f'cms-{stage}-storage-drivers',
        'ProjectionExpression': 'driverId',
        'FilterExpression': 'begins_with(driverId, :p)',
        'ExpressionAttributeValues': {':p': {'S': RENTAL_MEMBER_PREFIX}},
    }
    found: dict = {vid: [] for vid in vehicle_ids}
    while True:
        resp = ddb_client.scan(**s_kwargs)
        for raw in resp.get('Items', []):
            mid = (raw.get('driverId') or {}).get('S') or ''
            if mid in owner:
                found[owner[mid]].append(mid)
        lek = resp.get('LastEvaluatedKey')
        if not lek:
            break
        s_kwargs['ExclusiveStartKey'] = lek
    # A car counts as having members only when all of them exist: a run cut off
    # between a car's -1 and -2 rows must not give that car's trips all to -1,
    # which would differ from the rule the one-off and every later run use.
    return {vid: (sorted(ids) if set(ids) == set(rental_member_ids(vid)) else [])
            for vid, ids in found.items()}


def read_locations(
    stage: str,
    fleet_id: str,
    ddb_client: Any,
) -> dict:
    """Paginated Query of ``cms-{stage}-storage-fleet-locations`` by *fleet_id*.

    Returns ``{locationId: row}`` for all locations of the fleet.
    """
    table = f'cms-{stage}-storage-fleet-locations'
    q_kwargs: dict = {
        'TableName': table,
        'KeyConditionExpression': 'fleetId = :fid',
        'ExpressionAttributeValues': {':fid': {'S': fleet_id}},
    }
    result: dict = {}
    while True:
        resp = ddb_client.query(**q_kwargs)
        for raw in resp.get('Items', []):
            row = _deser_item(raw)
            loc_id = str(row.get('locationId') or '')
            if loc_id:
                result[loc_id] = row
        lek = resp.get('LastEvaluatedKey')
        if not lek:
            break
        q_kwargs['ExclusiveStartKey'] = lek
    return result


def read_vehicle_trips(
    stage: str,
    vehicle_id: str,
    from_ms: int,
    until_ms: int,
    ddb_client: Any,
) -> list:
    """Trips for *vehicle_id* in the time window, via vehicleId-startTime-index.

    Projection: tripId, startTime, writer, writerVersion.
    ``from_ms`` and ``until_ms`` are millisecond epoch timestamps (inclusive).
    Paginated to exhaustion.
    """
    table = f'cms-{stage}-storage-trips'
    q_kwargs: dict = {
        'TableName': table,
        'IndexName': 'vehicleId-startTime-index',
        'KeyConditionExpression': (
            'vehicleId = :vid'
            ' AND startTime BETWEEN :from_ms AND :until_ms'
        ),
        'ExpressionAttributeValues': {
            ':vid': {'S': vehicle_id},
            ':from_ms': {'N': str(int(from_ms))},
            ':until_ms': {'N': str(int(until_ms))},
        },
        'ProjectionExpression': 'tripId, startTime, #wr, writerVersion, driverId',
        'ExpressionAttributeNames': {'#wr': 'writer'},
    }
    items: list = []
    while True:
        resp = ddb_client.query(**q_kwargs)
        for raw in resp.get('Items', []):
            items.append(_deser_item(raw))
        lek = resp.get('LastEvaluatedKey')
        if not lek:
            break
        q_kwargs['ExclusiveStartKey'] = lek
    return items


def read_vehicle_events(
    stage: str,
    vehicle_id: str,
    from_ms: int,
    until_ms: int,
    ddb_client: Any,
) -> list:
    """Safety events of *vehicle_id* in the window, via ``vehicleId-timestamp-index``.

    Projection: eventId, tripId, writer, writerVersion. Paginated to exhaustion.
    Review cycle 4: the runner skips events that already exist (a trip already
    there keeps its events), writes the missing events of trips already there,
    and removes this writer's events whose trip does not exist.
    """
    q_kwargs: dict = {
        'TableName': f'cms-{stage}-storage-safety-events',
        'IndexName': 'vehicleId-timestamp-index',
        'KeyConditionExpression': 'vehicleId = :vid AND #ts BETWEEN :from_ms AND :until_ms',
        'ExpressionAttributeValues': {
            ':vid': {'S': vehicle_id},
            ':from_ms': {'N': str(int(from_ms))},
            ':until_ms': {'N': str(int(until_ms))},
        },
        'ProjectionExpression': 'eventId, tripId, #wr, writerVersion',
        'ExpressionAttributeNames': {'#wr': 'writer', '#ts': 'timestamp'},
    }
    items: list = []
    while True:
        resp = ddb_client.query(**q_kwargs)
        for raw in resp.get('Items', []):
            items.append(_deser_item(raw))
        lek = resp.get('LastEvaluatedKey')
        if not lek:
            break
        q_kwargs['ExclusiveStartKey'] = lek
    return items


def read_coverage_intervals(
    stage: str,
    vehicle_id: str,
    ddb_resource_table: Any,
) -> list:
    """All coverage intervals for *vehicle_id* via record_coverage.read_intervals.

    *ddb_resource_table* is a boto3 DynamoDB **resource** Table object for
    ``cms-{stage}-storage-record-coverage`` (the interface that
    ``record_coverage.read_intervals`` expects).
    """
    rc = _record_coverage()
    return rc.read_intervals(ddb_resource_table, vehicle_id)

# ── run_backfill: guards, reads, ordered writes, undo, count-back ────────────

#: Waits (seconds) between retries of a count-back's ``UnprocessedKeys``.
COUNT_BACK_DELAYS: tuple = (0.5, 1.0, 2.0, 4.0)
_sleep = time.sleep

#: A run given ``time_left_s`` starts no vehicle with less than this left (W1):
#: one vehicle's reads, writes and count-back stay well under it.
STOP_MARGIN_S: float = 120.0


def _table_name(stage: str, name: str) -> str:
    return f'cms-{stage}-storage-{name}'


def _vin_digest(vehicle: dict) -> str:
    return hashlib.sha256(str(vehicle.get('vin') or vehicle['vehicleId']).encode()).hexdigest()[:8]


def _strip_kind(item: dict) -> dict:
    return {k: v for k, v in item.items() if k != 'kind'}


def _write_batch(table: Any, items: list, key: str) -> None:
    """BatchWriteItem in 25s; boto3's batch writer resends UnprocessedItems."""
    if not items:
        return
    with table.batch_writer(overwrite_by_pkeys=[key]) as batch:
        for item in items:
            batch.put_item(Item=_strip_kind(item))


def _delete_batch(table: Any, ids: list, key: str) -> None:
    """BatchWriteItem deletes by key (an absent key is a no-op in DynamoDB)."""
    if not ids:
        return
    with table.batch_writer(overwrite_by_pkeys=[key]) as batch:
        for item_id in ids:
            batch.delete_item(Key={key: item_id})


def _count_own_trips(stage: str, trips: list, ddb_client: Any) -> int:
    """How many of *trips* the trips table holds as this writer at each trip's version.

    A strongly consistent ``BatchGetItem`` on the base table by ``tripId``
    (review cycle 1 W1). The ``vehicleId`` index is eventually consistent, so a
    count through it needed waits of 0.5-7.5 s and could still come up short
    with nothing lost. ``UnprocessedKeys`` are retried with a bounded backoff;
    keys still unprocessed after that are not counted (a short count undoes).
    """
    table = _table_name(stage, 'trips')
    want = {t['tripId']: t.get('writerVersion') for t in trips}
    keys = [{'tripId': {'S': tid}} for tid in want]
    found: set = set()
    for i in range(0, len(keys), 100):
        pending = keys[i:i + 100]
        for attempt in range(len(COUNT_BACK_DELAYS) + 1):
            resp = ddb_client.batch_get_item(RequestItems={table: {
                'Keys': pending,
                'ConsistentRead': True,
                'ProjectionExpression': 'tripId, #wr, writerVersion',
                'ExpressionAttributeNames': {'#wr': 'writer'},
            }})
            for raw in resp.get('Responses', {}).get(table, []):
                row = _deser_item(raw)
                tid = row.get('tripId')
                if tid in want and row.get('writer') == WRITER \
                        and row.get('writerVersion') == want[tid]:
                    found.add(tid)
            pending = resp.get('UnprocessedKeys', {}).get(table, {}).get('Keys', [])
            if not pending:
                break
            if attempt < len(COUNT_BACK_DELAYS):
                _sleep(COUNT_BACK_DELAYS[attempt])
    return len(found)


def _apply_coverage(cov_table: Any, action: dict) -> dict | None:
    """Write one coverage action; returns what an undo needs (None for ``exists``)."""
    rc = _record_coverage()
    if action['action'] == 'exists':
        return None
    wv = action['writerVersion']
    if action['action'] == 'put':
        item = rc.put_interval(cov_table, vehicle_id=action['vehicleId'], source='backfill',
                               from_date=action['fromDate'], until_date=action['untilDate'],
                               writer=WRITER, writer_version=wv)
        return {'action': 'put', 'item': item}
    if action['action'] == 'extend':
        rc.extend_interval(cov_table, vehicle_id=action['vehicleId'], source='backfill',
                           from_date=action['fromDate'], old_until=action['oldUntil'],
                           new_until=action['untilDate'], writer=WRITER,
                           writer_version=wv)
        return {'action': 'extend', 'action_item': action}
    raise ValueError(f"unknown coverage action {action['action']!r}")


def _undo_coverage(cov_table: Any, done: dict | None) -> None:
    """Remove the coverage a failed range wrote (R4: never cover a day left unwritten)."""
    if done is None:
        return
    rc = _record_coverage()
    if done['action'] == 'put':
        item = done['item']
        cov_table.delete_item(
            Key={rc.PK: item[rc.PK], rc.SK: item[rc.SK]},
            ConditionExpression='#ua = :ua',
            ExpressionAttributeNames={'#ua': 'updatedAt'},
            ExpressionAttributeValues={':ua': item['updatedAt']},
        )
    else:
        a = done['action_item']
        rc.shrink_interval(cov_table, vehicle_id=a['vehicleId'], source='backfill',
                           from_date=a['fromDate'], old_until=a['untilDate'],
                           new_until=a['oldUntil'], writer=WRITER,
                           writer_version=a['writerVersion'])


def _day_ms(day_iso: str) -> int:
    d = datetime.date.fromisoformat(day_iso)
    return int(datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC).timestamp() * 1000)


def _execute_plan(plan: list, *, stage: str, tables: dict, ddb_client: Any,
                  existing_ids: set | None = None, existing_events: list | None = None,
                  existing_trips: list | None = None) -> dict:
    """Run one vehicle's plan in order. Returns counts; raises nothing it can undo.

    With *existing_events* (the runner always passes them; review cycle 4), a
    planned event is written only if it does not exist yet, for a new trip or
    for a trip already there that lacks it (a run whose trip delete failed);
    an existing event is never rewritten. A trip already there lends its stored
    driver to an event written for it. Without *existing_events*, events are
    written only for the trips this run writes.
    """
    out = {'trips': 0, 'events': 0, 'trips_written': 0, 'events_written': 0,
           'coverage': {'put': 0, 'extend': 0, 'exists': 0},
           'failed': False, 'error': None, 'vehicle_update': 'none'}
    groups: list[tuple[dict, list]] = []
    tail: list = []
    for item in plan:
        if item['kind'] == 'coverage':
            groups.append((item, []))
        elif item['kind'] in ('trip', 'safety_event'):
            groups[-1][1].append(item)
        else:
            tail.append(item)
    for action, items in groups:
        trips = [i for i in items if i['kind'] == 'trip']
        events = [i for i in items if i['kind'] == 'safety_event']
        new_trips = [x for x in trips if x['tripId'] not in (existing_ids or set())]
        new_ids = {x['tripId'] for x in new_trips}
        # Review cycle 3 C2: events only for the trips this run writes. A trip already
        # there keeps its events as they are, even if today's inputs (its driver, its
        # booking's location) would generate them differently: never a trip and its
        # events from two different sets of inputs.
        new_events = [e for e in events if e['tripId'] in new_ids]
        if existing_events is not None:
            # Review cycle 4: also the missing events of trips already there, never an
            # event that exists; such an event takes its trip's stored driver.
            have = {e.get('eventId') for e in existing_events}
            present = set(existing_ids or ()) - new_ids
            stored_driver = {t.get('tripId'): t.get('driverId') for t in existing_trips or ()}
            new_events = []
            for e in events:
                if e['eventId'] in have or not (e['tripId'] in new_ids or e['tripId'] in present):
                    continue
                if e['tripId'] in present and e['tripId'] in stored_driver:
                    e = dict(e)
                    if stored_driver[e['tripId']] is None:
                        e.pop('driverId', None)
                    else:
                        e['driverId'] = stored_driver[e['tripId']]
                new_events.append(e)
        done = None
        try:
            done = _apply_coverage(tables['coverage'], action)   # coverage first (D7)
            # Events before their trips: a run killed between the two batches leaves
            # trips missing, which the next run re-plans with their events, never a
            # written trip whose events are lost (they would not be written again).
            _write_batch(tables['safety_events'], new_events, 'eventId')
            _write_batch(tables['trips'], new_trips, 'tripId')
            if trips:
                want = len({t['tripId'] for t in trips})
                counted = _count_own_trips(stage, trips, ddb_client)
                if counted < want:
                    raise RuntimeError(f"count-back {counted} of {want} trips")
        except Exception as exc:  # remove this range's rows, then its coverage; stop this vehicle
            out['failed'] = True
            out['error'] = f"{type(exc).__name__}: {exc}"
            if done is None:
                # Nothing of this run's coverage to remove: the coverage write itself
                # failed (so no row was written), or the range is ``exists``, inside
                # coverage written earlier, whose rows must stay (a re-run heals it).
                return out
            # Review cycle 1 W5: rows of a failed range must not outlive its coverage
            # (ADP never sees a backfilled trip outside coverage). The range's days were
            # not covered before this run, so every planned id goes; then the coverage.
            try:
                # Trips before their events (cycle 4 C1), the mirror of the write order: a
                # failed delete then leaves trips with their events, or events without trips,
                # never a trip whose events are gone.
                _delete_batch(tables['trips'], [t['tripId'] for t in trips], 'tripId')
                _delete_batch(tables['safety_events'], [e['eventId'] for e in events], 'eventId')
            except Exception as del_exc:
                # Rows may remain: keep the coverage over them, and say so.
                out['error'] += (f"; rows not removed ({type(del_exc).__name__}: {del_exc}),"
                                 " coverage kept over them")
                return out
            try:
                _undo_coverage(tables['coverage'], done)
            except Exception as undo_exc:  # reported, never hidden
                out['error'] += f"; undo failed: {undo_exc}"
            return out
        out['coverage'][action['action']] += 1
        out['trips'] += len(trips)
        out['events'] += len(events)
        out['trips_written'] += len(new_trips)
        out['events_written'] += len(new_events)
    for upd in tail:
        out['vehicle_update'] = _update_last_seen(tables['vehicles'], upd)
    return out


def _update_last_seen(vehicles_table: Any, upd: dict) -> str:
    """Last trip end position on the vehicle row; never creates a row, never older."""
    try:
        vehicles_table.update_item(
            Key={'vehicleId': upd['vehicleId']},
            UpdateExpression='SET lastLatitude = :lat, lastLongitude = :lng, '
                             'lastSeenAt = :ts, lastTripId = :tid',
            ConditionExpression='attribute_exists(vehicleId) AND '
                                '(attribute_not_exists(lastSeenAt) OR lastSeenAt < :ts)',
            ExpressionAttributeValues={
                ':lat': Decimal(str(upd['lastLatitude'])),
                ':lng': Decimal(str(upd['lastLongitude'])),
                ':ts': upd['lastSeenAt'],
                ':tid': upd['lastTripId'],
            },
        )
        return 'updated'
    except Exception as exc:
        code = getattr(exc, 'response', {}).get('Error', {}).get('Code') if hasattr(exc, 'response') else None
        if code == 'ConditionalCheckFailedException':
            return 'kept_newer'
        raise


#: The top-up catches up at most this many days (a missed run heals itself;
#: an older gap stays uncovered and ADP's generated history keeps it).
TOPUP_MAX_CATCHUP_DAYS: int = 7


def topup_start(intervals: list, first: str, until: str) -> str | None:
    """Where a vehicle's top-up starts: the catch-up window's first day.

    The top-up re-plans every day of its catch-up window ``[first, until)``
    that this writer covers or may cover, not only the days after its
    interval's end: a run killed between extending the interval and writing
    the day's trips (a Lambda timeout) leaves a covered day with no rows (R4),
    and only re-planning it heals it. Trips already present are not rewritten
    (the runner skips existing ids), so a healthy re-plan writes nothing.

    ``None`` if the vehicle has no backfill interval by this writer (never
    backfilled, so nothing to top up). Never before that writer's first
    covered day. An open own interval is refused: the backfill never writes one.

    Intervals of this writer at ANY version count (review cycle 1 W6): after a
    route-library rebuild or a duty-cycle change the run's version differs, and
    the vehicle must keep being topped up, not silently drop out as "never
    backfilled". Days inside the older version's interval are then covered
    elsewhere and skipped; new days get the new version's interval.
    """
    own = [it for it in intervals
           if str(it.get('coverageKey', '')).startswith('backfill#')
           and it.get('writer') == WRITER]
    if not own:
        return None
    if any(not it.get('untilDate') for it in own):
        raise Refused('an open backfill interval: the top-up only extends closed ones')
    return max(first, min(it['fromDate'] for it in own))


def run_backfill(
    *,
    dry_run: bool = True,
    vehicles: list | None = None,
    fleet_id: str | None = None,
    run_date: str | None = None,
    window_days: int = 90,
    day_range: tuple | None = None,
    library: dict | None = None,
    locations: dict | None = None,
    booking_source: 'BookingSource | None' = None,
    session: Any = None,
    stage: str | None = None,
    account_id: str | None = None,
    region: str = 'us-west-2',
    mode: str = 'backfill',
    time_left_s: Any = None,
) -> dict:
    """Plan (dry run) or write the backfill (or the daily top-up) for one fleet's vehicles.

    ``mode='topup'`` (D8, task 5.6): day ``D = run_date - 1``; per vehicle, from
    the end of its own ``backfill`` interval (at most ``TOPUP_MAX_CATCHUP_DAYS``
    back) through ``D``. A vehicle never backfilled is skipped; a day inside a
    ``live`` interval is neither written nor covered, so the interval is not
    extended across it.

    ``dry_run=False`` passes :func:`check_apply_guards` first (staging only,
    the STS account); a dry run installs :func:`install_dry_run_guard` so no
    write can happen. Per vehicle: coverage first, then its trips and events,
    a count-back, and an undo of the coverage if anything failed (R4).

    The duty cycle is loaded once, and the run's ``writerVersion`` is
    :func:`writer_version_for` the library and the duty cycle (W6).
    *time_left_s* (the Lambda's remaining time, in seconds) stops the run
    cleanly between vehicles when less than ``STOP_MARGIN_S`` is left (W1):
    the rest are reported ``stopped_for_time`` and counted in
    ``totals['stopped']``, never cut off between a coverage write and its rows.
    """
    if library is None:
        raise Refused('a route library is required (task 5.1)')
    duty = load_duty_cycle()
    writer_version = writer_version_for(library, duty)
    stage = stage or 'staging'
    session = session or boto3.Session(region_name=region)
    if dry_run:
        install_dry_run_guard(session)
    else:
        check_apply_guards(stage=stage, account_id=account_id,
                           sts_client=session.client('sts'))
    ddb = session.client('dynamodb', region_name=region)
    res = session.resource('dynamodb', region_name=region)
    tables = {
        'coverage': res.Table(_table_name(stage, 'record-coverage')),
        'trips': res.Table(_table_name(stage, 'trips')),
        'safety_events': res.Table(_table_name(stage, 'safety-events')),
        'vehicles': res.Table(_table_name(stage, 'vehicles')),
    }
    run_date = run_date or datetime.datetime.now(_UTC).date().isoformat()
    if vehicles is None:
        if not fleet_id:
            raise Refused('--fleet is required')
        vehicles = read_fleet_vehicles(stage, fleet_id, ddb)
    fleets = {v.get('fleetId') for v in vehicles}
    if locations is None:
        locations = {}
        for f in sorted(x for x in fleets if x):
            locations.update(read_locations(stage, f, ddb))
    # Drivers come from the drivers table (assignedVehicleId); a caller that
    # passes vehicles with assignedDriverId already resolved keeps it.
    drivers = None
    if any(v.get('fleetId') != _RENTAL_FLEET_ID and 'assignedDriverId' not in v
           for v in vehicles):
        drivers = read_driver_assignments(stage, ddb)
    # Rental cars' car-share members, by the same rule the one-off assignment used.
    members = None
    rental_ids = [v['vehicleId'] for v in vehicles
                  if v.get('fleetId') == _RENTAL_FLEET_ID and 'rentalMembers' not in v]
    if rental_ids:
        members = read_rental_members(stage, rental_ids, ddb)
    if mode not in ('backfill', 'topup'):
        raise Refused(f'unknown mode {mode!r}')
    if mode == 'topup':
        d_day = datetime.date.fromisoformat(run_date) - datetime.timedelta(days=1)
        first = (d_day - datetime.timedelta(days=TOPUP_MAX_CATCHUP_DAYS - 1)).isoformat()
        until = (d_day + datetime.timedelta(days=1)).isoformat()
    elif day_range is not None:
        first, until = day_range
    else:
        rd = datetime.date.fromisoformat(run_date)
        first = (rd - datetime.timedelta(days=window_days)).isoformat()
        until = run_date
    if _RENTAL_FLEET_ID in fleets:
        if booking_source is None:
            raise Refused('rental vehicles need a booking source (U4)')
        prefetch = getattr(booking_source, 'prefetch', None)
        if prefetch is not None:
            try:   # by fleet, not known locations (W1); applies _BOOKING_LOOKBACK_DAYS itself
                prefetch(_RENTAL_FLEET_ID, first, until)
            except Exception as exc:
                raise Refused(f'bookings unreadable, nothing written or covered: {exc}') from exc

    report = {'dry_run': dry_run, 'run_date': run_date, 'window': [first, until],
              'writer_version': writer_version,
              'vehicles': {}, 'stats': {}, 'totals': {'trips': 0, 'events': 0, 'failed': 0,
                                                      'stopped': 0, 'trips_written': 0,
                                                      'events_written': 0,
                                                      'put': 0, 'extend': 0, 'exists': 0}}
    for index, row in enumerate(vehicles):
        if time_left_s is not None and time_left_s() < STOP_MARGIN_S:
            for rest in vehicles[index:]:
                report['vehicles'][_vin_digest(rest)] = {'skipped': 'stopped_for_time'}
            report['totals']['stopped'] = len(vehicles) - index
            break
        vehicle = dict(row)                                   # the row as read, plus the driver
        if drivers is not None and vehicle.get('fleetId') != _RENTAL_FLEET_ID \
                and 'assignedDriverId' not in vehicle:
            vehicle['assignedDriverId'] = drivers.get(vehicle['vehicleId'])
        if members is not None and vehicle.get('fleetId') == _RENTAL_FLEET_ID \
                and 'rentalMembers' not in vehicle:
            vehicle['rentalMembers'] = members.get(vehicle['vehicleId'], [])
        key = _vin_digest(vehicle)
        try:
            intervals = read_coverage_intervals(stage, vehicle['vehicleId'], tables['coverage'])
            v_first = first
            if mode == 'topup':
                v_first = topup_start(intervals, first, until)
                if v_first is None:
                    _bump(report['stats'], 'topup_never_backfilled')
                    report['vehicles'][key] = {'skipped': 'never_backfilled'}
                    continue
                if v_first >= until:
                    _bump(report['stats'], 'topup_already_current')
                    report['vehicles'][key] = {'skipped': 'already_current'}
                    continue
            existing = read_vehicle_trips(stage, vehicle['vehicleId'], _day_ms(v_first),
                                          _day_ms(until), ddb)
            events_there = read_vehicle_events(stage, vehicle['vehicleId'], _day_ms(v_first),
                                               _day_ms(until), ddb)
            plan = plan_writes_for_vehicle(
                vehicle, run_date, window_days, library=library, locations=locations,
                booking_source=booking_source, existing_trips=existing,
                existing_intervals=intervals, day_range=(v_first, until), stats=report['stats'],
                duty=duty, writer_version=writer_version)
            # Review cycle 4 W3: this writer's events whose trip neither exists nor is
            # planned (a run killed between the events and the trips batches, then an
            # input change). Our trips never cross a UTC midnight, so an event's trip
            # is always inside the window read.
            trip_ids = ({t['tripId'] for t in existing}
                        | {p['tripId'] for p in plan if p['kind'] == 'trip'})
            orphans = [e['eventId'] for e in events_there
                       if e.get('writer') == WRITER and e.get('tripId') not in trip_ids]
            if orphans:
                _bump(report['stats'], 'orphan_events_removed', len(orphans))
                if not dry_run:
                    _delete_batch(tables['safety_events'], orphans, 'eventId')
        except RouteMismatch:
            raise
        except Exception as exc:
            report['vehicles'][key] = {'failed': True, 'error': f'{type(exc).__name__}: {exc}'}
            report['totals']['failed'] += 1
            continue
        if dry_run:
            report['vehicles'][key] = {
                'planned_trips': sum(1 for p in plan if p['kind'] == 'trip'),
                'planned_events': sum(1 for p in plan if p['kind'] == 'safety_event'),
                'coverage': [p['action'] for p in plan if p['kind'] == 'coverage']}
            report['totals']['trips'] += report['vehicles'][key]['planned_trips']
            report['totals']['events'] += report['vehicles'][key]['planned_events']
            continue
        out = _execute_plan(plan, stage=stage, tables=tables, ddb_client=ddb,
                            existing_ids={t['tripId'] for t in existing},
                            existing_events=events_there, existing_trips=existing)
        report['vehicles'][key] = out
        report['totals']['trips'] += out['trips']
        report['totals']['events'] += out['events']
        report['totals']['trips_written'] += out['trips_written']
        report['totals']['events_written'] += out['events_written']
        for k in ('put', 'extend', 'exists'):
            report['totals'][k] += out['coverage'][k]
        if out['failed']:
            report['totals']['failed'] += 1
    return report


def main(argv: list | None = None) -> int:
    """CLI. Exit 0 done (or dry run), 1 a vehicle failed, 2 refused before writing."""
    import argparse
    import json as _json
    p = argparse.ArgumentParser(description='Backfill managed-fleet trips and safety events '
                                            '(ADP spec 2026-10-04-cms-adp-convergence-stage2 D7/D8).')
    p.add_argument('--mode', choices=('backfill', 'topup'), default='backfill')
    p.add_argument('--fleet', help='fleet slug (one chunk per run)')
    p.add_argument('--run-date', help='B, a UTC date (default today)')
    p.add_argument('--window-days', type=int, default=90)
    p.add_argument('--route-library', required=True)
    p.add_argument('--route-library-digest', required=True)
    p.add_argument('--stage', choices=('staging',), default='staging')
    p.add_argument('--account-id')
    p.add_argument('--apply', action='store_true')
    p.add_argument('--region', default='us-west-2')
    a = p.parse_args(argv)
    if not a.fleet:
        print('refused: --fleet is required (one fleet per run)', file=sys.stderr)
        return 2
    try:
        library = _route_library().load(a.route_library, expected_digest=a.route_library_digest)
        booking_source = None
        if a.fleet == _RENTAL_FLEET_ID:
            account = a.account_id or boto3.client('sts').get_caller_identity()['Account']
            booking_source = AthenaBookingSource(stage=a.stage, account=account)
        report = run_backfill(dry_run=not a.apply, fleet_id=a.fleet, run_date=a.run_date,
                              window_days=a.window_days, library=library,
                              booking_source=booking_source, stage=a.stage,
                              account_id=a.account_id, region=a.region, mode=a.mode)
    except Refused as exc:
        print(f'refused: {exc}', file=sys.stderr)
        return 2
    print(_json.dumps(report, indent=2, sort_keys=True, default=str))
    return 1 if report['totals']['failed'] else 0


if __name__ == '__main__':
    sys.exit(main())
