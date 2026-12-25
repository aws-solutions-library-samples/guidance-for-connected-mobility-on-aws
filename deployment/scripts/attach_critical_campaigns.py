#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Write the compiled ``cms-critical-*`` car campaigns and attach them to cars (``make critical-campaigns``).

The deployer step for critical events 2b (spec ``.kiro/specs/2026-12-10-critical-events-stage-2``, decisions 46 and
50; the staging-only spec script ``run/attach_critical_campaigns.py`` it replaces). Three rules (tire blowout, severe
wheel vibration, engine stall while moving) and the crash rows need a FleetWise Edge campaign on the car that uploads
the samples when the car-side condition holds. The Fleet API and the portals refuse ``cms-critical-*`` names, so
this script is the only writer of those rows.

Input: a ``compile_critical_campaigns.py --out-dir`` directory. Its ``campaigns.json`` is
``{"metadata": {"java_validated", ...}, "campaigns": [template rows]}``.

Targets: ``--vin`` (repeatable) or ``--all-fwe-cars`` (every vehicles row whose ``dataSource`` is
``vehicle-telemetry`` or ``onboard-fwe``, at most ``--max-cars``). With ``--all-fwe-cars`` a car whose model doesn't
resolve, whose decoder manifest no compiled row is pinned to, or whose campaign set would be over FleetWise Edge's
sample memory (``car_memory_errors``, the per-car check ``assign_campaign`` runs) gets a ``SKIP`` line; with
``--vin`` it is refused.

Refusals (exit 2, nothing written):

* ``metadata.java_validated`` not exactly ``true``; an empty ``campaigns`` list;
* a compiled row whose ``campaignName`` is not ``cms-critical-<event>``, whose ``campaignId`` is not
  ``<campaignName>#<restrictToDecoderManifest>``, whose ``targetArn`` is not ``template``, which carries
  ``sourceFleetId``, ``decoderManifestId`` or a key outside ``TEMPLATE_KEYS``, or has no ``owner``, or a duplicate
  ``campaignId``;
* a ``--vin`` with no vehicles row (or one naming another VIN), that is not an FWE car, whose model has no ACTIVE
  row, whose model's decoder manifest no compiled row is pinned to, or whose campaign set would be over FleetWise
  Edge's sample memory;
* ``--all-fwe-cars`` matching more than ``--max-cars`` cars;
* a row already stored under a planned key that has no ``createdAt``, names another ``campaignName`` or
  ``targetArn``, or carries ``sourceFleetId`` or ``decoderManifestId`` (decision 50: the fleet status route would
  cascade onto it);
* a prod stage (a name starting ``prod`` or ``prd``) without ``--confirm-prod <account>``, or a ``--confirm-prod`` that isn't the
  caller's account.

What it writes to ``cms-<stage>-campaigns`` (each planned row is compared with the stored row on ``MANAGED_KEYS``):

* ``CREATE``: absent, written with ``PutItem`` conditioned on ``attribute_not_exists(campaignId)``, ``createdAt``
  stamped;
* ``UNCHANGED``: equal, not written, so a re-run writes nothing;
* ``UPDATE``: different (a changed rule), ``UpdateItem`` setting only ``MANAGED_KEYS`` and ``updatedAt``,
  conditioned on the ``createdAt`` and ``updatedAt`` it read. The sync fields the campaign sync processor keeps on a
  per-car row (``syncId``, ``carSyncId``, ``syncStatus``, ...) are left alone; the car gets the new scheme at its
  next check-in, since the scheme sync ID is a hash of the scheme.

Per-car rows follow ``data_processing_api.assign_campaign``: ``campaignId <name>-<VIN>``, ``targetArn vehicle:<VIN>``,
``RUNNING``, the template's scheme, signals, owner, description and pin; no ``decoderManifestId`` and no
``sourceFleetId``. ``cms-critical-*`` rows in the table that this compile doesn't produce (templates, and per-car
rows of the target cars) are listed as ``STALE`` and left.

Modes: default dry run (``readonly_guard.install_process_guard()`` before any client; reads only); ``--apply``
(``install_allowlist_guard({"PutItem", "UpdateItem"})``; each action is added to the run record BEFORE its write);
``--rollback RECORD`` (a dry run listing what it would undo; with ``--apply``,
``install_allowlist_guard({"DeleteItem", "UpdateItem"})``) deletes the rows that run created, each conditioned on the
``createdAt`` it stamped, and puts back the managed fields of the rows it updated, conditioned on the ``updatedAt``
it stamped. The record is checked before any AWS call (``check_record``): only ``cms-critical-*`` IDs, and an
UPDATE's ``before`` only the managed keys with the ``campaignName`` and ``targetArn`` its ID implies and the owner
``oem``. Every row ``--apply`` writes must carry a non-empty ``owner`` (checked before the first write). No write of
this script touches a row carrying ``sourceFleetId`` or ``decoderManifestId`` (``NO_CASCADE`` in every condition).
``--record`` must be under ``deployment/.critical-campaigns/`` or the temp directory.

``--apply`` prints the run record's path before the first write.

Exit codes: 0 done, 2 refusal with nothing written, 1 AWS or other error, or a conditional failure after earlier
rows were written, or any AWS error during the writes ("N row(s) written; run --rollback <record>").
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
_LAMBDA_DIR = os.path.join(os.path.dirname(os.path.dirname(HERE)), 'services', 'data_processing', 'lambda')
for _p in (HERE, os.path.join(HERE, '_lib'), _LAMBDA_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import model_check  # noqa: E402  (read-only helpers; no AWS at import)

REGION_DEFAULT = 'us-west-2'
PROD_STAGE_PREFIXES = ('prod', 'prd')  # prod, prd, production, ...
RECORD_DIR_DEFAULT = os.path.join(os.path.dirname(HERE), '.critical-campaigns')
NAME_PREFIX = 'cms-critical-'
NAME_RE = re.compile(r'cms-critical-[a-z0-9_]+')
FWE_DATA_SOURCES = frozenset({'vehicle-telemetry', 'onboard-fwe'})
MAX_CARS_DEFAULT = 500
FORBIDDEN_FIELDS = ('sourceFleetId', 'decoderManifestId')
# Every key a compiled template row may carry.
TEMPLATE_KEYS = frozenset({'campaignId', 'campaignName', 'status', 'targetArn', 'description', 'owner',
                           'collectionScheme', 'signalsToCollect', 'restrictToDecoderManifest'})
# The fields this script owns on a row; an UPDATE sets only these (and updatedAt).
MANAGED_KEYS = ('campaignName', 'targetArn', 'status', 'description', 'owner', 'collectionScheme',
                'signalsToCollect', 'restrictToDecoderManifest')
PUT_CONDITION = 'attribute_not_exists(campaignId)'
# No write of this script may touch a row that cascades (decision 50) or carries the legacy manifest field.
NO_CASCADE = 'attribute_not_exists(sourceFleetId) AND attribute_not_exists(decoderManifestId)'
DELETE_CONDITION = 'createdAt = :c AND ' + NO_CASCADE
RESTORE_CONDITION = 'updatedAt = :u AND ' + NO_CASCADE
# One rule for what the forward path writes and what --rollback accepts (security review p439 c2 S2).
PIN_RE = re.compile(r'[A-Za-z0-9._-]+')
VIN_RE = re.compile(r'[A-Za-z0-9]+')
TEMPLATE_ID_RE = re.compile(r'(cms-critical-[a-z0-9_]+)#(' + PIN_RE.pattern + ')')
CAR_ID_RE = re.compile(r'(cms-critical-[a-z0-9_]+)-(' + VIN_RE.pattern + ')')
# The status each row type carries: compiled templates are ACTIVE, per-car rows RUNNING.
ROW_STATUS = {'template': 'ACTIVE', 'car': 'RUNNING'}
# The only owner compile_critical_campaigns.py writes (its _OWNER; pinned equal by a test). A rollback restores the
# before-image's owner, so a record naming any other owner is refused (security review p424s3 c1 S1).
OEM_OWNER = 'oem'


class Refusal(Exception):
    """A check failed before any write; exit 2."""


class PartialWrite(Exception):
    """A conditional failure after earlier rows were written; exit 1 (roll back)."""


# ── input ────────────────────────────────────────────────────────────────────────────────────────────────────────
def load_campaigns(in_dir: str) -> list:
    """The template rows of ``<in_dir>/campaigns.json`` (numbers as ``Decimal``), after every row check."""
    path = os.path.join(in_dir, 'campaigns.json')
    try:
        with open(path, encoding='utf-8') as fh:
            doc = json.load(fh, parse_float=Decimal, parse_int=Decimal)
    except (OSError, ValueError) as exc:
        raise Refusal(f'cannot read {path}: {exc}') from exc
    if not isinstance(doc, dict) or not isinstance(doc.get('metadata'), dict):
        raise Refusal(f'{path}: no metadata object (an old compiler output?)')
    if doc['metadata'].get('java_validated') is not True:
        raise Refusal(f'{path}: metadata.java_validated is {doc["metadata"].get("java_validated", "missing")!r}, '
                      'not true; compile with the Java check (no --no-java-check)')
    rows = doc.get('campaigns')
    if not isinstance(rows, list) or not rows:
        raise Refusal(f'{path}: campaigns is empty or not a list')
    seen = set()
    for row in rows:
        check_template(row)
        if row['campaignId'] in seen:
            raise Refusal(f'duplicate campaignId {row["campaignId"]}')
        seen.add(row['campaignId'])
    return rows


def check_template(row) -> None:
    if not isinstance(row, dict):
        raise Refusal(f'campaign row is not an object: {row!r}')
    name, cid, pin = row.get('campaignName'), row.get('campaignId'), row.get('restrictToDecoderManifest')
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise Refusal(f'campaignName {name!r} is not exactly cms-critical-<event>')
    if not isinstance(pin, str) or not PIN_RE.fullmatch(pin):
        raise Refusal(f'{name}: restrictToDecoderManifest {pin!r} is not a decoder manifest name')
    if row.get('status') != ROW_STATUS['template']:
        raise Refusal(f'{cid}: status {row.get("status")!r} is not {ROW_STATUS["template"]!r}')
    if cid != f'{name}#{pin}':
        raise Refusal(f'campaignId {cid!r} does not match campaignName {name!r} and its pin {pin!r}')
    if row.get('targetArn') != 'template':
        raise Refusal(f'{cid}: targetArn {row.get("targetArn")!r} is not "template"')
    if not isinstance(row.get('owner'), str) or not row['owner']:
        raise Refusal(f'{cid}: no owner (assign_campaign always writes one)')
    for field in FORBIDDEN_FIELDS:
        if field in row:
            raise Refusal(f'{cid}: carries {field}')
    unknown = sorted(set(row) - TEMPLATE_KEYS)
    if unknown:
        raise Refusal(f'{cid}: unknown key(s) {unknown}; a per-car row would drop them')


# ── rows ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def template_item(row: dict) -> dict:
    return dict(row)


def attach_item(template: dict, vin: str) -> dict:
    """A per-car RUNNING row, as ``data_processing_api.assign_campaign`` writes one (no fleet or legacy manifest)."""
    name = template['campaignName']
    item = {
        'campaignId': f'{name}-{vin}',
        'campaignName': name,
        'targetArn': f'vehicle:{vin}',
        'status': 'RUNNING',
        'collectionScheme': template['collectionScheme'],
        'signalsToCollect': template['signalsToCollect'],
        'owner': template['owner'],
        'restrictToDecoderManifest': template['restrictToDecoderManifest'],
    }
    if template.get('description'):
        item['description'] = template['description']
    return item


class _ModelRefs:
    """``modelManifestName`` → ``decoderManifestRef`` of its highest ACTIVE row, read once per model."""

    def __init__(self, models_tbl):
        self.tbl, self.cache = models_tbl, {}

    def ref(self, model: str) -> str:
        """The decoder manifest name; :class:`ValueError` with the reason when it doesn't resolve."""
        if model not in self.cache:
            try:
                active = model_check.require_active_model(self.tbl, model)
            except model_check.ModelNotActive as exc:
                self.cache[model] = ValueError(str(exc))
            else:
                ref = active.get('decoderManifestRef')
                self.cache[model] = ref if isinstance(ref, str) and ref else ValueError(
                    f'model {model} has no decoderManifestRef')
        got = self.cache[model]
        if isinstance(got, ValueError):
            raise got
        return got


def _car_ref(vehicle: dict, refs: _ModelRefs) -> str:
    """The car's decoder manifest, or :class:`ValueError` naming why it has none."""
    if vehicle.get('dataSource') not in FWE_DATA_SOURCES:
        raise ValueError(f'dataSource {vehicle.get("dataSource")!r} is not an FWE car')
    model = vehicle.get('modelManifestName')
    if not isinstance(model, str) or not model.strip():
        raise ValueError('vehicles row names no modelManifestName')
    return refs.ref(model)


def select_vins(vehicles_tbl, models_tbl, templates: list, *, vins: list, all_fwe: bool, max_cars: int,
                print_fn=print) -> list:
    """``[(vin, ref)]`` to attach. ``--vin``: every car must resolve. ``--all-fwe-cars``: others get SKIP lines."""
    refs = _ModelRefs(models_tbl)
    pins = {t['restrictToDecoderManifest'] for t in templates}
    out = []
    if not all_fwe:
        if len(set(vins)) != len(vins):
            raise Refusal(f'--vin repeated: {vins}')
        for vin in vins:
            if not isinstance(vin, str) or not VIN_RE.fullmatch(vin):
                raise Refusal(f'--vin {vin!r} is not letters and digits only (empty or padded included)')
            item = vehicles_tbl.get_item(Key={'vehicleId': vin}).get('Item')
            if not item:
                raise Refusal(f'--vin {vin}: no row in the vehicles table')
            if item.get('vin') != vin:
                raise Refusal(f'--vin {vin}: vehicles row names vin {item.get("vin")!r}')
            try:
                ref = _car_ref(item, refs)
            except ValueError as exc:
                raise Refusal(f'--vin {vin}: {exc}') from exc
            if ref not in pins:
                raise Refusal(f'--vin {vin}: decoder manifest {ref}; no compiled row is pinned to it')
            out.append((vin, ref))
        return out
    kwargs = {'ProjectionExpression': 'vehicleId, vin, dataSource, modelManifestName'}
    cars = []
    while True:
        resp = vehicles_tbl.scan(**kwargs)
        cars.extend(i for i in resp.get('Items', []) if i.get('dataSource') in FWE_DATA_SOURCES)
        if 'LastEvaluatedKey' not in resp:
            break
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
    if len(cars) > max_cars:
        raise Refusal(f'--all-fwe-cars matches {len(cars)} FWE cars, over --max-cars {max_cars}; '
                      'raise --max-cars or name cars with --vin')
    for item in sorted(cars, key=lambda i: str(i.get('vin'))):
        vin = item.get('vin')
        if not isinstance(vin, str) or not vin or vin != item.get('vehicleId'):
            print_fn(f'SKIP vehicleId {item.get("vehicleId")!r}: vin {vin!r} is not the row key')
            continue
        if not VIN_RE.fullmatch(vin):
            print_fn(f'SKIP {vin!r}: not letters and digits only')
            continue
        try:
            ref = _car_ref(item, refs)
        except ValueError as exc:
            print_fn(f'SKIP {vin}: {exc}')
            continue
        if ref not in pins:
            print_fn(f'SKIP {vin}: decoder manifest {ref}; no compiled row is pinned to it')
            continue
        out.append((vin, ref))
    return out


def plan_items(templates: list, cars: list) -> list:
    """Every desired row: templates first, then per-car rows."""
    items = [template_item(t) for t in templates]
    for vin, ref in cars:
        items.extend(attach_item(t, vin) for t in templates if t['restrictToDecoderManifest'] == ref)
    return items


def _managed(row: dict) -> dict:
    return {k: row.get(k) for k in MANAGED_KEYS}


def classify(item: dict, stored) -> str:
    """``CREATE``, ``UNCHANGED`` or ``UPDATE``; :class:`Refusal` for a stored row this script must not touch."""
    if stored is None:
        return 'CREATE'
    cid = item['campaignId']
    for field in FORBIDDEN_FIELDS:
        if field in stored:
            raise Refusal(f'{cid}: stored row carries {field}; remove it by hand first (decision 50)')
    if not stored.get('createdAt'):
        raise Refusal(f'{cid}: stored row has no createdAt; not written by this step')
    for key in ('campaignName', 'targetArn'):
        if stored.get(key) != item.get(key):
            raise Refusal(f'{cid}: stored {key} {stored.get(key)!r} is not {item.get(key)!r}')
    return 'UNCHANGED' if _managed(stored) == _managed(item) else 'UPDATE'


def changed_keys(item: dict, stored) -> list:
    """The managed keys an UPDATE changes (printed in the plan, so the cause shows in the dry run)."""
    return [k for k in MANAGED_KEYS if (stored or {}).get(k) != item.get(k)]


def stale_ids(campaigns_tbl, items: list, vins: set) -> list:
    """Stored ``cms-critical-*`` rows this compile doesn't produce: templates, and per-car rows of target cars."""
    wanted = {i['campaignId'] for i in items}
    kwargs = {'FilterExpression': 'begins_with(campaignId, :p)', 'ExpressionAttributeValues': {':p': NAME_PREFIX},
              'ProjectionExpression': 'campaignId, targetArn'}
    out = []
    while True:
        resp = campaigns_tbl.scan(**kwargs)
        for row in resp.get('Items', []):
            arn = row.get('targetArn')
            ours = arn == 'template' or (isinstance(arn, str) and arn.startswith('vehicle:') and arn[8:] in vins)
            if ours and row['campaignId'] not in wanted:
                out.append(row['campaignId'])
        if 'LastEvaluatedKey' not in resp:
            break
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
    return sorted(out)


def car_memory_errors(campaigns_tbl, items: list, cars: list) -> dict:
    """``{vin: [message]}``: cars whose campaign set would be over FleetWise Edge's sample memory.

    The per-car check ``data_processing_api.assign_campaign`` runs (``_buffer_cap_errors_for_cars``): the car's
    RUNNING rows (``all`` and ``vehicle:<VIN>``), minus the stored rows this plan writes (same ``campaignId``), plus
    the planned per-car rows, through ``fwe_collection_estimate.estimate``; only ``SAMPLE_MEMORY_OVER_FWE_LIMIT``
    counts. A STALE ``cms-critical-*`` row keeps running on the car, so it is counted. One paginated
    ``status-index`` query for all cars. Unreadable stored rows are skipped, as the route does. A car already over
    budget because of its other campaigns blocks a ``--vin`` re-run even when its rows are unchanged.
    """
    import campaign_options  # noqa: PLC0415  (services/data_processing/lambda; no AWS at import)
    import fwe_collection_estimate  # noqa: PLC0415
    if not cars:
        return {}
    kwargs = {'IndexName': 'status-index', 'KeyConditionExpression': '#s = :s',
              'ExpressionAttributeNames': {'#s': 'status'}, 'ExpressionAttributeValues': {':s': 'RUNNING'}}
    running = []
    while True:
        resp = campaigns_tbl.query(**kwargs)
        running.extend(resp.get('Items', []))
        if 'LastEvaluatedKey' not in resp:
            break
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
    planned_ids = {i['campaignId'] for i in items}
    all_rows, by_vin = [], {}
    for row in running:
        if row.get('campaignId') in planned_ids:
            continue
        arn = row.get('targetArn')
        if arn == 'all':
            all_rows.append(row)
        elif isinstance(arn, str) and arn.startswith('vehicle:'):
            by_vin.setdefault(arn[len('vehicle:'):], []).append(row)
    planned = {}
    for item in items:
        if item['targetArn'].startswith('vehicle:'):
            planned.setdefault(item['targetArn'][len('vehicle:'):], []).append(item)

    def groups(row):
        return campaign_options.estimator_groups({'collectionScheme': row.get('collectionScheme') or {},
                                                  'signalsToCollect': row.get('signalsToCollect') or []})

    profile = fwe_collection_estimate.load_profile_data()
    out = {}
    for vin, _ref in cars:
        entries = []
        for row in all_rows + by_vin.get(vin, []):
            try:
                entry = groups(row)
            except Exception:  # noqa: BLE001  (the route skips unreadable rows the same way)
                continue
            if entry.get('upload_interval_s') is not None and entry['upload_interval_s'] <= 0:
                continue
            entries.append(entry)
        entries.extend(groups(i) for i in planned.get(vin, []))
        est = fwe_collection_estimate.estimate(entries, profile, lake_enabled=True)
        errs = [r.get('reason', 'estimator refusal') for r in est.get('refusals', [])
                if r.get('code') == 'SAMPLE_MEMORY_OVER_FWE_LIMIT']
        if errs:
            out[vin] = errs
    return out


# ── run record ───────────────────────────────────────────────────────────────────────────────────────────────────
def save_record(path: str, record: dict) -> None:
    """Write atomically (temp file in the same directory, then rename), flushed to disk."""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.critical_campaigns.', dir=d)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(record, fh, indent=2, sort_keys=True, default=_json_default)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _json_default(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, set):
        return sorted(value)
    raise TypeError(f'not JSON: {type(value).__name__}')


def load_record(path: str, table_name: str) -> dict:
    try:
        with open(path, encoding='utf-8') as fh:
            record = json.load(fh, parse_float=Decimal, parse_int=Decimal)
    except (OSError, ValueError) as exc:
        raise Refusal(f'cannot read run record {path}: {exc}') from exc
    if not isinstance(record, dict) or record.get('table') != table_name:
        got = record.get('table') if isinstance(record, dict) else None
        raise Refusal(f'run record {path} is for table {got!r}, not {table_name!r}')
    check_record(record, path)
    return record


def _row_shape(cid: str) -> tuple:
    """``(campaignName, targetArn, status, pin or None)`` a ``campaignId`` this script writes implies."""
    m = TEMPLATE_ID_RE.fullmatch(cid) if isinstance(cid, str) else None
    if m:
        return m.group(1), 'template', ROW_STATUS['template'], m.group(2)
    m = CAR_ID_RE.fullmatch(cid) if isinstance(cid, str) else None
    if m:
        return m.group(1), f'vehicle:{m.group(2)}', ROW_STATUS['car'], None
    raise Refusal(f'run record entry {cid!r} is not a cms-critical-* row this step writes')


def check_record(record: dict, path: str) -> None:
    """Refuse a run record that names anything this step would not write itself (security review p439 c1 W).

    The record is operator-supplied input to a writer that gets past the routes' S12 refusal, so it is held to the
    forward path's rules: an ISO-8601 UTC stamp; every entry a ``cms-critical-*`` template or per-car ID with action
    CREATE or UPDATE; an UPDATE's ``before`` only ``MANAGED_KEYS``, its ``campaignName`` and ``targetArn`` the ones
    the ID implies, its ``owner`` exactly ``OEM_OWNER``.
    """
    stamp = record.get('stamp')
    try:
        parsed = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        raise Refusal(f'run record {path}: stamp {stamp!r} is not an ISO-8601 UTC time')
    entries = record.get('entries')
    if not isinstance(entries, list):
        raise Refusal(f'run record {path}: entries is not a list')
    for entry in entries:
        if not isinstance(entry, dict):
            raise Refusal(f'run record {path}: entry {entry!r} is not an object')
        name, arn, status, pin = _row_shape(entry.get('campaignId'))
        if entry.get('action') not in ('CREATE', 'UPDATE'):
            raise Refusal(f'run record entry {entry.get("campaignId")}: action {entry.get("action")!r}')
        if entry.get('action') == 'UPDATE':
            before = entry.get('before')
            if not isinstance(before, dict) or set(before) - set(MANAGED_KEYS):
                raise Refusal(f'run record entry {entry["campaignId"]}: before holds keys outside the managed ones')
            if before.get('campaignName') != name or before.get('targetArn') != arn:
                raise Refusal(f'run record entry {entry["campaignId"]}: before names {before.get("campaignName")!r} '
                              f'{before.get("targetArn")!r}, not {name!r} {arn!r}')
            if before.get('status') != status:
                raise Refusal(f'run record entry {entry["campaignId"]}: before status {before.get("status")!r}, '
                              f'not {status!r}')
            ref = before.get('restrictToDecoderManifest')
            if not isinstance(ref, str) or not PIN_RE.fullmatch(ref) or (pin is not None and ref != pin):
                raise Refusal(f'run record entry {entry["campaignId"]}: before pin {ref!r} does not fit the row')
            if before.get('owner') != OEM_OWNER:
                raise Refusal(f'run record entry {entry["campaignId"]}: before owner {before.get("owner")!r}, '
                              f'not {OEM_OWNER!r}')
            if not isinstance(entry.get('before_updatedAt'), (str, type(None))):
                raise Refusal(f'run record entry {entry["campaignId"]}: before_updatedAt is not a string')


def _is_conditional_failure(exc) -> bool:
    return getattr(exc, 'response', {}).get('Error', {}).get('Code') == 'ConditionalCheckFailedException'


def update_condition(stored: dict) -> tuple:
    """``(ConditionExpression, values)``: the row still has the ``createdAt`` and ``updatedAt`` this run read."""
    values = {':c': stored['createdAt']}
    if stored.get('updatedAt') is None:
        return 'createdAt = :c AND attribute_not_exists(updatedAt) AND ' + NO_CASCADE, values
    values[':u0'] = stored['updatedAt']
    return 'createdAt = :c AND updatedAt = :u0 AND ' + NO_CASCADE, values


def _update_kwargs(item: dict, stored: dict, stamp: str) -> dict:
    """SET each managed key the planned row has (REMOVE the ones it lacks) and ``updatedAt``."""
    names, values, sets, removes = {}, {}, [], []
    for n, key in enumerate(MANAGED_KEYS + ('updatedAt',)):
        names[f'#k{n}'] = key
        value = stamp if key == 'updatedAt' else item.get(key)
        if value is None:
            removes.append(f'#k{n}')
        else:
            values[f':v{n}'] = value
            sets.append(f'#k{n} = :v{n}')
    condition, cond_values = update_condition(stored)
    values.update(cond_values)
    expr = 'SET ' + ', '.join(sets) + (' REMOVE ' + ', '.join(removes) if removes else '')
    return {'Key': {'campaignId': item['campaignId']}, 'UpdateExpression': expr,
            'ConditionExpression': condition, 'ExpressionAttributeNames': names,
            'ExpressionAttributeValues': values}


# ── modes ────────────────────────────────────────────────────────────────────────────────────────────────────────
def run_attach(templates: list, tables: dict, *, vins: list, all_fwe: bool, max_cars: int, apply: bool,
               record_path: str, table_name: str, stamp: str, print_fn=print) -> int:
    campaigns_tbl = tables['campaigns']
    cars = select_vins(tables['vehicles'], tables['models'], templates, vins=vins, all_fwe=all_fwe,
                       max_cars=max_cars, print_fn=print_fn)
    over = car_memory_errors(campaigns_tbl, plan_items(templates, cars), cars)
    if over and not all_fwe:
        vin = sorted(over)[0]
        raise Refusal(f'--vin {vin}: over the FleetWise Edge sample memory with these campaigns: {over[vin][0]}')
    for vin in sorted(over):
        print_fn(f'SKIP {vin}: over the FleetWise Edge sample memory with these campaigns: {over[vin][0]}')
    cars = [(v, r) for v, r in cars if v not in over]
    items = plan_items(templates, cars)
    actions = []
    for item in items:
        stored = campaigns_tbl.get_item(Key={'campaignId': item['campaignId']}, ConsistentRead=True).get('Item')
        actions.append((classify(item, stored), item, stored))
    for action, item, stored in actions:
        why = f' ({", ".join(changed_keys(item, stored))})' if action == 'UPDATE' else ''
        print_fn(f'{action:9} {item["campaignId"]}{why}')
    stale = stale_ids(campaigns_tbl, items, {v for v, _ in cars})
    for cid in stale:
        print_fn(f'STALE     {cid} (left: this compile does not produce it)')
    counts = {a: sum(1 for x, _, _ in actions if x == a) for a in ('CREATE', 'UPDATE', 'UNCHANGED')}
    print_fn(f'{len(items)} row(s) for {len(templates)} template(s) and {len(cars)} car(s) in {table_name}: '
             f'{counts["CREATE"]} create, {counts["UPDATE"]} update, {counts["UNCHANGED"]} unchanged, '
             f'{len(stale)} stale')
    todo = [(a, i, s) for a, i, s in actions if a != 'UNCHANGED']
    if not apply:
        print_fn('(dry run: nothing written; --apply writes)')
        return 0
    if not todo:
        print_fn('nothing to write')
        return 0
    record = {'table': table_name, 'stamp': stamp, 'entries': []}
    print_fn(f'run record {record_path} (for --rollback)')
    written = 0
    try:
        written = _write_all(campaigns_tbl, todo, record, record_path, stamp, print_fn)
    except (Refusal, PartialWrite):
        raise
    except Exception as exc:
        done = sum(1 for e in record['entries'] if e['status'] == 'written')
        raise PartialWrite(f'{type(exc).__name__}: {exc}. {done} row(s) written; run --rollback {record_path}') from exc
    print_fn(f'{written} row(s) written; run record {record_path}')
    return 0


def _write_all(campaigns_tbl, todo: list, record: dict, record_path: str, stamp: str, print_fn) -> int:
    # Fail closed before the first write, whatever the caller (security review p424s3 c1 S2): every campaign row
    # carries a non-empty owner, and the owner guard exempts these writes on that basis.
    for _action, item, _stored in todo:
        if not isinstance(item.get('owner'), str) or not item['owner']:
            raise Refusal(f'{item.get("campaignId")}: no owner on a row to write; nothing written')
    written = 0
    for action, item, stored in todo:
        entry = {'campaignId': item['campaignId'], 'action': action, 'status': 'pending'}
        if action == 'UPDATE':
            entry['before'] = _managed(stored)
            entry['before_updatedAt'] = stored.get('updatedAt')
        record['entries'].append(entry)
        save_record(record_path, record)  # before the call: a crash after it still leaves the key to roll back
        try:
            if action == 'CREATE':
                campaigns_tbl.put_item(Item={**item, 'createdAt': stamp}, ConditionExpression=PUT_CONDITION)
            else:
                campaigns_tbl.update_item(**_update_kwargs(item, stored, stamp))
        except Exception as exc:
            if not _is_conditional_failure(exc):
                raise
            entry['status'] = 'not_written'
            save_record(record_path, record)
            if written:
                raise PartialWrite(f'{item["campaignId"]} changed during the run; stopped. {written} row(s) '
                                   f'written; run --rollback {record_path}') from exc
            raise Refusal(f'{item["campaignId"]} changed during the run; stopped, nothing written') from exc
        entry['status'] = 'written'
        written += 1
        save_record(record_path, record)
        print_fn(f'  wrote {action.lower()} {item["campaignId"]}')
    return written


def run_rollback(tables: dict, *, record_path: str, table_name: str, apply: bool, print_fn=print) -> int:
    campaigns_tbl = tables['campaigns']
    record = load_record(record_path, table_name)
    stamp = record['stamp']
    left = []
    targets = [e for e in record['entries'] if e.get('status') in ('pending', 'written')]
    for entry in targets:
        if entry['action'] == 'CREATE':
            print_fn(f'ROLLBACK  delete {entry["campaignId"]}')
            continue
        stored = campaigns_tbl.get_item(Key={'campaignId': entry['campaignId']}, ConsistentRead=True).get('Item') or {}
        print_fn(f'ROLLBACK  restore {entry["campaignId"]}')
        for k in MANAGED_KEYS:
            if stored.get(k) != entry['before'].get(k):
                print_fn(f'            {k}: {json.dumps(stored.get(k), default=_json_default)} -> '
                         f'{json.dumps(entry["before"].get(k), default=_json_default)}')
    if not apply:
        print_fn(f'(dry run: {len(targets)} row(s) to roll back; add --apply to write)')
        return 0
    for entry in targets:
        key = {'campaignId': entry['campaignId']}
        try:
            if entry.get('action') == 'CREATE':
                campaigns_tbl.delete_item(Key=key, ConditionExpression=DELETE_CONDITION,
                                          ExpressionAttributeValues={':c': stamp})
                print_fn(f'  deleted {entry["campaignId"]}')
            elif entry.get('action') == 'UPDATE':
                before = entry.get('before') or {}
                names, values, sets, removes = {}, {':u': stamp}, [], []
                for n, k in enumerate(MANAGED_KEYS):
                    names[f'#k{n}'] = k
                    if before.get(k) is None:
                        removes.append(f'#k{n}')
                    else:
                        values[f':v{n}'] = before[k]
                        sets.append(f'#k{n} = :v{n}')
                names['#u'] = 'updatedAt'
                if entry.get('before_updatedAt'):
                    values[':ub'] = entry['before_updatedAt']
                    sets.append('#u = :ub')
                else:
                    removes.append('#u')
                expr = ('SET ' + ', '.join(sets) if sets else '') + (' REMOVE ' + ', '.join(removes) if removes else '')
                campaigns_tbl.update_item(Key=key, UpdateExpression=expr.strip(),
                                          ConditionExpression=RESTORE_CONDITION, ExpressionAttributeNames=names,
                                          ExpressionAttributeValues=values)
                print_fn(f'  restored {entry["campaignId"]}')
            else:
                raise Refusal(f'run record entry {entry["campaignId"]} has action {entry.get("action")!r}')
        except Refusal:
            raise
        except Exception as exc:
            if not _is_conditional_failure(exc):
                raise
            if entry.get('status') == 'pending':
                # Recorded before its write, which didn't happen (the run stopped there): nothing to undo.
                print_fn(f'  {entry["campaignId"]}: not written by this run, or changed since; left as is')
                entry['status'] = 'not_written'
                save_record(record_path, record)
                continue
            print_fn(f'  {entry["campaignId"]}: absent or changed since this run; left')
            left.append(entry['campaignId'])
            continue
        entry['status'] = 'rolled_back'
        save_record(record_path, record)
    if left:
        print_fn(f'{len(left)} row(s) not rolled back: {left}')
        return 1
    undone = sum(1 for e in targets if e.get('status') == 'rolled_back')
    print_fn(f'{undone} row(s) rolled back, {len(targets) - undone} not written, in {table_name}')
    return 0


# ── CLI ──────────────────────────────────────────────────────────────────────────────────────────────────────────
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Write compiled cms-critical-* car campaigns and attach them to cars '
                                            '(dry run by default).')
    p.add_argument('--in-dir', help='compile_critical_campaigns.py --out-dir directory (holds campaigns.json)')
    target = p.add_mutually_exclusive_group()
    target.add_argument('--vin', action='append', default=[], help='car to attach (repeatable)')
    target.add_argument('--all-fwe-cars', action='store_true',
                        help='every vehicles row with dataSource vehicle-telemetry or onboard-fwe')
    p.add_argument('--max-cars', type=int, default=MAX_CARS_DEFAULT,
                   help=f'refuse --all-fwe-cars above this many cars (default {MAX_CARS_DEFAULT})')
    p.add_argument('--stage', required=True, help='deployment stage')
    p.add_argument('--region', default=REGION_DEFAULT)
    p.add_argument('--confirm-prod', metavar='ACCOUNT', help='required for a prod stage: the caller account ID')
    p.add_argument('--record', help='run record path for --apply (default: deployment/.critical-campaigns/'
                                    '<stage>-<region>-<UTC>.json)')
    p.add_argument('--apply', action='store_true', help='write the plan (or, with --rollback, the rollback)')
    p.add_argument('--rollback', metavar='RECORD', help='undo the run that wrote this run record (dry run '
                                                       'unless --apply)')
    return p


def _install_guard(args) -> None:
    import readonly_guard  # noqa: PLC0415
    if args.apply and args.rollback:
        readonly_guard.install_allowlist_guard(frozenset({'DeleteItem', 'UpdateItem'}))
    elif args.apply:
        readonly_guard.install_allowlist_guard(frozenset({'PutItem', 'UpdateItem'}))
    else:
        readonly_guard.install_process_guard()


def check_record_path(path: str) -> None:
    """A run record lives in ``deployment/.critical-campaigns/`` (gitignored) or the temp directory."""
    real = os.path.realpath(path)
    roots = [os.path.realpath(RECORD_DIR_DEFAULT), os.path.realpath(tempfile.gettempdir())]
    if not any(os.path.commonpath([real, r]) == r for r in roots):
        raise Refusal(f'--record {path} is outside {RECORD_DIR_DEFAULT} and the temp directory')


def check_account(stage: str, account: str, confirm_prod) -> None:
    if confirm_prod is not None and confirm_prod != account:
        raise Refusal(f'--confirm-prod {confirm_prod} is not the caller account {account}')
    if stage.startswith(PROD_STAGE_PREFIXES) and confirm_prod is None:
        raise Refusal(f'stage {stage} is prod: pass --confirm-prod {account} after checking the target')


def _tables(args) -> dict:
    import boto3  # noqa: PLC0415
    session = boto3.Session(region_name=args.region)
    account = session.client('sts').get_caller_identity()['Account']
    check_account(args.stage, account, args.confirm_prod)
    ddb = session.resource('dynamodb')
    return {
        'campaigns': ddb.Table(f'cms-{args.stage}-campaigns'),
        'vehicles': ddb.Table(f'cms-{args.stage}-storage-vehicles'),
        'models': ddb.Table(f'cms-{args.stage}-model-manifest'),
    }


def main(argv=None, tables=None, print_fn=print, account=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if not re.fullmatch(r'[a-z0-9-]+', args.stage or ''):
            raise Refusal(f'--stage {args.stage!r} is not a stage name')
        if args.max_cars < 1:
            raise Refusal('--max-cars must be at least 1')
        templates = None
        table_name = f'cms-{args.stage}-campaigns'
        if args.rollback:
            if args.in_dir or args.vin or args.all_fwe_cars or args.record:
                raise Refusal('--rollback takes only the run record (and --apply)')
            load_record(args.rollback, table_name)  # validated before any client exists
        else:
            if not args.in_dir:
                raise Refusal('--in-dir is required')
            if not args.vin and not args.all_fwe_cars:
                raise Refusal('name the cars: --vin <VIN> (repeatable) or --all-fwe-cars')
            templates = load_campaigns(args.in_dir)
            if args.record:
                check_record_path(args.record)
        _install_guard(args)  # before any client exists
        if tables is None:
            tables = _tables(args)
        else:
            check_account(args.stage, account or '', args.confirm_prod)
        if args.rollback:
            return run_rollback(tables, record_path=args.rollback, table_name=table_name, apply=args.apply,
                                print_fn=print_fn)
        now = datetime.now(timezone.utc)
        record_path = args.record or os.path.join(
            RECORD_DIR_DEFAULT, f'{args.stage}-{args.region}-{now.strftime("%Y%m%dT%H%M%SZ")}.json')
        return run_attach(templates, tables, vins=args.vin, all_fwe=args.all_fwe_cars, max_cars=args.max_cars,
                          apply=args.apply, record_path=record_path, table_name=table_name,
                          stamp=now.isoformat(), print_fn=print_fn)
    except Refusal as exc:
        print(f'REFUSED: {exc}', file=sys.stderr)
        return 2
    except PartialWrite as exc:
        print(f'[error] {exc}', file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f'[error] {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
