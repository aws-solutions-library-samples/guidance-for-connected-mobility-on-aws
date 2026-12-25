# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Vehicle attribute write routes and the fleet change event (spec 2026-12-17-platform-core-modules, D12 and
Design § 10 "Write rules").

- ``PATCH /api/v1/vehicles/{id}/attributes``: sets (or, for JSON ``null``, removes) the per-car build and operational
  attributes the catalogue lets ``platform-admin`` write. One ``UpdateItem`` that names fields by path only; the
  ``attributes`` and ``ecuHardware`` maps are never replaced. A map that doesn't exist yet is created in two steps
  (``SET m.k`` with ``attribute_exists(m)``, then on a failure ``SET m = :map`` with ``attribute_not_exists(m)``,
  then the first step again). Every ``UpdateItem`` carries ``attribute_exists(vehicleId)``, so a car deleted between
  the read and the write never comes back as a stub row.
- ``POST /api/v1/vehicle-attributes/imports``: up to 1,000 rows ``{vin, attributes}``, ``dryRun`` true by default,
  one result per row. The same rules per row, for the names whose catalogue writers include ``import`` (so never
  ``ownerType``). An unknown VIN is refused for that row and never created.
- ``put_fleet_changed_event``: one ``vehicle-attributes-changed`` event (``scope: fleet``) on the default bus after a
  fleet write. Best effort: a failure is logged and counted in ``VehicleAttributesEventPutFailed``.

``ownerType`` (D12): ``PATCH`` may set only ``fleet`` or ``company``, from a car whose raw ``attributes.fleetType`` is
missing or blank or reads as ``fleet`` or ``company``. It refuses ``customer``, a car that reads ``customer``, an
ambiguous raw value and clearing; writing the value a car already reads is a no-op. The write is conditional on the
raw value read, so a concurrent change can't be overwritten. The critical-events engine's ``FleetTypeLookup`` caches
a car's value for 10 minutes (``TTL_MS``).

The role gate (``platform-admin``, read-only beside ``fleet-viewer``) is the caller's (``index.py``).
Python 3.9 (main_api runtime).
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import vehicle_attribute_routes as _routes

logger = logging.getLogger(__name__)

# Must equal the contract's vehicleAttributes.changeEvent (test_vehicle_attributes_fleet_event.py).
VEHICLE_ATTRIBUTES_EVENT_SOURCE = 'platform.vehicle-attributes'
VEHICLE_ATTRIBUTES_EVENT_DETAIL_TYPE = 'vehicle-attributes-changed'
EVENT_PUT_FAILED_METRIC = 'VehicleAttributesEventPutFailed'

MAX_IMPORT_ROWS = 1000
PATCH_WRITER = 'platform-admin'
IMPORT_WRITER = 'import'
OWNER_TYPE = 'ownerType'
OWNER_TYPE_TARGETS = ('fleet', 'company')
BENCH_VIN_PREFIX = 'MRBS'
OWNER_TYPE_CACHE_NOTE = ("The critical-events engine caches a car's ownerType for up to 10 minutes, "
                         "so a change reaches alert routing within that time.")
_MAX_ATTEMPTS = 3

_events_client = None


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# --- catalogue ---------------------------------------------------------------------------------------------------


def _writable(catalogue: dict, writer: str) -> Tuple[Dict[str, dict], Dict[str, dict]]:
    """(plain name -> spec, family name -> spec) that ``writer`` may write: per-car build and operational names stored
    on the vehicle row whose catalogue writers include ``writer``. Model-, fleet- and identity-sourced names, and
    ``silBench`` (bench registration only), never qualify."""
    plain = {a['name']: a for a in catalogue['attributes']
             if a.get('kind') in ('build', 'operational') and a['stored']['table'] == 'vehicles'
             and writer in (a.get('writers') or [])}
    families = {f['name']: f for f in catalogue.get('families', [])
                if f['stored']['table'] == 'vehicles' and writer in (f.get('writers') or [])}
    return plain, families


def _typed_ok(value: Any, spec: dict) -> bool:
    """The catalogue type check the resolver applies (dates: ``YYYY-MM-DD`` exactly and a real calendar date)."""
    va = _routes._resolver()
    return va._typed(value, spec) is not va._ABSENT


def _ecus(model: Optional[dict]) -> set:
    ecus = (model or {}).get('ecus')
    if not isinstance(ecus, list):
        return set()
    return {e['ecu'] for e in ecus if isinstance(e, dict) and isinstance(e.get('ecu'), str)}


def _is_bench(vehicle: dict) -> bool:
    ids = (vehicle.get('vehicleId'), vehicle.get('vin'))
    return any(isinstance(i, str) and i.startswith(BENCH_VIN_PREFIX) for i in ids) or vehicle.get('silBench') is True


_MISSING = object()


def _raw_owner(vehicle: dict) -> Any:
    attrs = vehicle.get('attributes')
    if not isinstance(attrs, dict) or 'fleetType' not in attrs:
        return _MISSING
    return attrs['fleetType']


# --- plan --------------------------------------------------------------------------------------------------------


class _Plan:
    """What one row's write sets and removes, by storage path, plus the owner guard."""

    def __init__(self):
        self.sets: List[Tuple[Tuple[str, ...], Any]] = []
        self.removes: List[Tuple[str, ...]] = []
        self.names: List[str] = []
        self.unchanged: List[str] = []
        self.owner_raw: Any = None  # the raw attributes.fleetType the owner write is conditional on
        self.writes_owner = False

    def empty(self) -> bool:
        return not self.sets and not self.removes


def _plan(vehicle: dict, attributes: Any, *, writer: str, catalogue: dict, model_row) -> _Plan:
    """Validate every name and value before any write; raise ``Refused`` on the first problem."""
    if not isinstance(attributes, dict) or not attributes:
        raise Refused(400, 'Body must be a non-empty object of attribute names to values')
    if _is_bench(vehicle):
        raise Refused(409, 'Bench rows belong to bench registration; their attributes are not written here')
    plain, families = _writable(catalogue, writer)
    plan = _Plan()
    model = _MISSING
    for name, value in attributes.items():
        if not isinstance(name, str):
            raise Refused(400, 'Attribute names must be strings')
        if name in plain:
            spec = plain[name]
            if name == OWNER_TYPE:
                _plan_owner(plan, vehicle, value, catalogue)
                continue
            path = tuple(spec['stored']['field'].split('.'))
            if value is None:
                plan.removes.append(path)
            elif not _typed_ok(value, spec):
                raise Refused(400, f'{name}: value is not a valid {spec["type"]} for this attribute')
            else:
                plan.sets.append((path, value))
            plan.names.append(name)
            continue
        family_name, dot, key = name.partition('.')
        family = families.get(family_name) if dot else None
        if family is None:
            raise Refused(400, f'{name}: not an attribute this route writes')
        if not re.fullmatch(family['keyPattern'], key):
            raise Refused(400, f'{name}: key does not match {family["keyPattern"]}')
        if model is _MISSING:
            model = model_row()
        if key not in _ecus(model):
            raise Refused(400, f"{name}: {key} is not an ECU of this car's model version")
        path = (family['stored']['field'], key)
        if value is None:
            ecu_map = vehicle.get(path[0])
            if isinstance(ecu_map, dict) and key in ecu_map:
                plan.removes.append(path)
        elif not isinstance(value, str) or not re.fullmatch(family['valuePattern'], value):
            raise Refused(400, f'{name}: value does not match {family["valuePattern"]}')
        else:
            plan.sets.append((path, value))
        plan.names.append(name)
    return plan


def _plan_owner(plan: _Plan, vehicle: dict, value: Any, catalogue: dict) -> None:
    if value is None:
        raise Refused(400, 'ownerType cannot be cleared')
    if value not in OWNER_TYPE_TARGETS:
        raise Refused(400, 'ownerType may be set only to fleet or company')
    raw = _raw_owner(vehicle)
    current, ambiguous = _routes._resolver().owner_type_of(None if raw is _MISSING else raw,
                                                           catalogue['ownerTypeReadMap'])
    if ambiguous:
        raise Refused(409, 'ownerType: the car carries an ambiguous owner value; fix it before changing ownerType')
    if current == 'customer':
        raise Refused(409, 'ownerType: a privately owned car is not moved here')
    if current == value:
        plan.unchanged.append(OWNER_TYPE)
        return
    plan.sets.append((('attributes', 'fleetType'), value))
    plan.owner_raw = raw
    plan.writes_owner = True
    plan.names.append(OWNER_TYPE)


# --- write -------------------------------------------------------------------------------------------------------


class _Expr:
    def __init__(self):
        self.names: Dict[str, str] = {}
        self.values: Dict[str, Any] = {}

    def name(self, segment: str) -> str:
        for placeholder, existing in self.names.items():
            if existing == segment:
                return placeholder
        placeholder = f'#n{len(self.names)}'
        self.names[placeholder] = segment
        return placeholder

    def path(self, path: Tuple[str, ...]) -> str:
        return '.'.join(self.name(p) for p in path)

    def value(self, value: Any) -> str:
        placeholder = f':v{len(self.values)}'
        self.values[placeholder] = value
        return placeholder


def _update_args(plan: _Plan, create_maps: set) -> Optional[dict]:
    """One UpdateItem for ``plan``. A map in ``create_maps`` is set whole with ``attribute_not_exists``; any other map
    is written by path with ``attribute_exists``."""
    expr = _Expr()
    set_parts, remove_parts = [], []
    conditions = [f"attribute_exists({expr.name('vehicleId')})"]
    new_maps: Dict[str, dict] = {}
    path_maps = set()
    for path, value in plan.sets:
        if len(path) > 1 and path[0] in create_maps:
            new_maps.setdefault(path[0], {})[path[1]] = value
            continue
        if len(path) > 1:
            path_maps.add(path[0])
        set_parts.append(f'{expr.path(path)} = {expr.value(value)}')
    for path in plan.removes:
        if len(path) > 1 and path[0] in create_maps:
            continue  # the map is absent, so there is nothing to remove
        if len(path) > 1:
            path_maps.add(path[0])
        remove_parts.append(expr.path(path))
    for map_name, members in sorted(new_maps.items()):
        set_parts.append(f'{expr.name(map_name)} = {expr.value(members)}')
        conditions.append(f'attribute_not_exists({expr.name(map_name)})')
    for map_name in sorted(path_maps):
        conditions.append(f'attribute_exists({expr.name(map_name)})')
    if not set_parts and not remove_parts:
        return None
    if plan.writes_owner:
        owner = expr.path(('attributes', 'fleetType'))
        if plan.owner_raw is _MISSING:
            conditions.append(f'attribute_not_exists({owner})')
        elif 'attributes' not in create_maps:
            conditions.append(f'{owner} = {expr.value(plan.owner_raw)}')
    silbench = expr.name('silBench')
    conditions.append(f'(attribute_not_exists({silbench}) OR {silbench} <> {expr.value(True)})')
    update = ' '.join(part for part in (
        ('SET ' + ', '.join(set_parts)) if set_parts else '',
        ('REMOVE ' + ', '.join(remove_parts)) if remove_parts else '') if part)
    return {'UpdateExpression': update, 'ConditionExpression': ' AND '.join(conditions),
            'ExpressionAttributeNames': expr.names, 'ExpressionAttributeValues': expr.values}


def _error_code(exc: Exception) -> str:
    return (getattr(exc, 'response', None) or {}).get('Error', {}).get('Code', '')


def _write(table, vehicle_id: str, plan: _Plan, replan) -> None:
    """Send the plan, path-first. On a refused attempt, re-read the row (``replan``) and create each map it lacks."""
    create_maps: set = set()
    for _attempt in range(_MAX_ATTEMPTS):
        args = _update_args(plan, create_maps)
        if args is None:
            return
        try:
            table.update_item(Key={'vehicleId': vehicle_id}, **args)
            return
        except Exception as exc:  # noqa: BLE001 - only the two DynamoDB refusals retry
            code = _error_code(exc)
            if code not in ('ConditionalCheckFailedException', 'ValidationException'):
                raise
            vehicle, plan = replan()
            maps = {path[0] for path, _ in plan.sets if len(path) > 1}
            next_create = {m for m in maps if not isinstance(vehicle.get(m), dict)}
            if code == 'ValidationException' and next_create == create_maps:
                raise  # not a missing-map refusal: don't retry the same write
            create_maps = next_create
    raise Refused(409, 'The car changed while it was being written; retry')


def _read_vehicle(dynamodb, vehicle_id: str) -> Optional[dict]:
    return dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')).get_item(
        Key={'vehicleId': vehicle_id}, ConsistentRead=True).get('Item')


def _apply(dynamodb, vehicle: dict, attributes: dict, *, writer: str, dry_run: bool) -> _Plan:
    catalogue = _routes._catalogue()
    vehicle_id = vehicle['vehicleId']

    def model_row():
        return _routes._model_row(dynamodb, vehicle)

    plan = _plan(vehicle, attributes, writer=writer, catalogue=catalogue, model_row=model_row)
    if dry_run or plan.empty():
        return plan

    def replan():
        fresh = _read_vehicle(dynamodb, vehicle_id)
        if fresh is None:
            raise Refused(404, f'Vehicle {vehicle_id} not found')
        return fresh, _plan(fresh, attributes, writer=writer, catalogue=catalogue,
                            model_row=lambda: _routes._model_row(dynamodb, fresh))

    _write(dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')), vehicle_id, plan, replan)
    return plan


def _parse_body(event: dict) -> Any:
    raw = event.get('body')
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        raise Refused(400, 'Body must be JSON') from None


def _response(status: int, body: dict, headers: dict) -> dict:
    return _routes._response(status, body, headers)


def patch_vehicle_attributes(vehicle_id: str, event: dict, *, dynamodb, headers: dict) -> dict:
    """``PATCH /api/v1/vehicles/{id}/attributes`` (``platform-admin`` only, checked by the caller)."""
    try:
        body = _parse_body(event)
        vehicle = _read_vehicle(dynamodb, vehicle_id)
        if vehicle is None:
            return _response(404, {'error': f'Vehicle {vehicle_id} not found'}, headers)
        plan = _apply(dynamodb, vehicle, body, writer=PATCH_WRITER, dry_run=False)
    except Refused as refused:
        return _response(refused.status, {'error': refused.message}, headers)
    out = {'vehicleId': vehicle_id, 'updated': plan.names, 'unchanged': plan.unchanged}
    if OWNER_TYPE in attributes_names(body):
        out['note'] = OWNER_TYPE_CACHE_NOTE
    return _response(200, out, headers)


def attributes_names(body: Any) -> List[str]:
    return [k for k in body] if isinstance(body, dict) else []


def _find_by_vin(dynamodb, vin: str) -> Optional[dict]:
    """GetItem on vehicleId = VIN, then the vin-index (vehicleId differs from the VIN on some rows)."""
    item = _read_vehicle(dynamodb, vin)
    if item is not None:
        return item
    items = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')).query(
        IndexName='vin-index', KeyConditionExpression='vin = :vin', ExpressionAttributeValues={':vin': vin},
        ProjectionExpression='vehicleId').get('Items') or []
    if len(items) != 1 or not isinstance(items[0].get('vehicleId'), str):
        return None
    return _read_vehicle(dynamodb, items[0]['vehicleId'])


def import_vehicle_attributes(event: dict, *, dynamodb, headers: dict) -> dict:
    """``POST /api/v1/vehicle-attributes/imports`` (``platform-admin`` only, checked by the caller)."""
    try:
        body = _parse_body(event)
    except Refused as refused:
        return _response(refused.status, {'error': refused.message}, headers)
    if not isinstance(body, dict) or not isinstance(body.get('rows'), list):
        return _response(400, {'error': 'Body must be {"rows": [{"vin", "attributes"}], "dryRun": bool}'}, headers)
    dry_run = body.get('dryRun', True)
    if not isinstance(dry_run, bool):
        return _response(400, {'error': 'dryRun must be true or false'}, headers)
    rows = body['rows']
    if len(rows) > MAX_IMPORT_ROWS:
        return _response(400, {'error': f'At most {MAX_IMPORT_ROWS} rows per import'}, headers)

    results = []
    for row in rows:
        vin = row.get('vin') if isinstance(row, dict) else None
        if not isinstance(vin, str) or not vin:
            results.append({'vin': vin if isinstance(vin, str) else None, 'ok': False, 'error': 'Row needs a vin'})
            continue
        try:
            vehicle = _find_by_vin(dynamodb, vin)
            if vehicle is None:
                raise Refused(404, 'Unknown VIN; the import never creates a car')
            plan = _apply(dynamodb, vehicle, row.get('attributes'), writer=IMPORT_WRITER, dry_run=dry_run)
            results.append({'vin': vin, 'ok': True, 'attributes': plan.names, 'written': not dry_run})
        except Refused as refused:
            results.append({'vin': vin, 'ok': False, 'error': refused.message})
        except Exception as exc:  # noqa: BLE001 - one row's failure doesn't stop the batch
            logger.error('vehicle attribute import: row write failed: %s', type(exc).__name__)
            results.append({'vin': vin, 'ok': False, 'error': 'Write failed'})
    return _response(200, {'dryRun': dry_run, 'results': results}, headers)


# --- fleet change event ------------------------------------------------------------------------------------------


def _emit_metric(name: str) -> None:
    """One EMF count line (namespace Platform/VehicleAttributes, dimension stage)."""
    print(json.dumps({
        '_aws': {'Timestamp': int(datetime.now(timezone.utc).timestamp() * 1000),
                 'CloudWatchMetrics': [{'Namespace': 'Platform/VehicleAttributes', 'Dimensions': [['stage']],
                                        'Metrics': [{'Name': name, 'Unit': 'Count'}]}]},
        'stage': os.environ.get('DEPLOYMENT_STAGE', 'unknown'),
        name: 1,
    }))


def put_fleet_changed_event(fleet_id: str) -> None:
    """Put one vehicle-attributes-changed event for a fleet write on the default bus.

    Best effort: the fleet row is already written, so a failure (an exception, or a ``FailedEntryCount`` above 0)
    is logged and counted in ``VehicleAttributesEventPutFailed`` and the write still succeeds.
    """
    global _events_client
    try:
        if _events_client is None:
            import boto3  # noqa: PLC0415 - created on first use
            _events_client = boto3.client('events')
        resp = _events_client.put_events(Entries=[{
            'Source': VEHICLE_ATTRIBUTES_EVENT_SOURCE,
            'DetailType': VEHICLE_ATTRIBUTES_EVENT_DETAIL_TYPE,
            'Detail': json.dumps({'scope': 'fleet', 'fleetId': fleet_id}),
        }])
        if resp.get('FailedEntryCount'):
            raise RuntimeError(f"PutEvents refused the entry: {resp.get('Entries')}")
    except Exception:  # noqa: BLE001 - the write has happened; the event is best effort
        logger.exception('vehicle-attributes-changed event not put for fleet %s', str(fleet_id)[:128])
        _emit_metric(EVENT_PUT_FAILED_METRIC)
