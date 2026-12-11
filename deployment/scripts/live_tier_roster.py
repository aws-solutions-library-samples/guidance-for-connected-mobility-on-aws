# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live-tier roster — cms-{stage} D10/task-6.1. Runbook: docs/runbooks/live-tier-roster.md."""
from __future__ import annotations
import argparse, datetime, hashlib, os, sys
import boto3
from _lib.record_coverage import KINDS_BY_SOURCE

SIZE_SPLIT = {
    25:  {'demo-rental-carshare': 7, 'demo-lastmile-delivery': 7,
          'demo-field-service': 6, 'demo-city-public': 5},
    50:  {'demo-rental-carshare':14, 'demo-lastmile-delivery':14,
          'demo-field-service':12, 'demo-city-public':10},
    100: {'demo-rental-carshare':28, 'demo-lastmile-delivery':28,
          'demo-field-service':24, 'demo-city-public':20},
    200: {'demo-rental-carshare':56, 'demo-lastmile-delivery':56,
          'demo-field-service':48, 'demo-city-public':40},
}
FWE_CAP = 10
# The tier stays at step 1 (user decision 2026-10-22, ADP spec 2026-10-04-cms-adp-convergence-stage2
# tasks 8.1-8.3 descoped): --size above this is refused. Raising it is a new decision, made here.
MAX_APPROVED_SIZE = 25
RENTAL_IN_STEP1: bool = False
RANK_SALT = 'live-tier-v1'
DEMO_FLEETS = tuple(SIZE_SPLIT[25])      # stable fleet-name order
_RANKING_SK = '#rental-ranking'
_WRITER = 'live_tier_roster'
_WRITER_VERSION = '1.0'

# Booked-share Athena query constant.  Referenced by _install_dry_run_guard
# so the guard can verify the exact query string.
# Use as: _BOOKED_SHARE_QUERY.format(database=database)
_BOOKED_SHARE_QUERY = (
    "SELECT location_id,"
    " SUM(CAST(date_diff('second', start_at, end_at) AS DOUBLE) / 3600.0) AS hours"
    " FROM {database}.booking_requests"
    " WHERE fleet_id = ?"
    " AND outcome = 'fulfilled'"
    " AND date(start_at) >= date(?)"
    " GROUP BY location_id"
)

# Open do-not-drive recalls, from the source the recall agent cites (AVX
# agents/fi_recall_warranty/sql/select_recalls.sql): ADP recall_vehicle_status joined with
# recall_campaigns_received. Unremedied (remedied not TRUE) rows of campaigns whose
# do_not_drive is not FALSE: TRUE, or NULL (unreadable; treated as do-not-drive, so the
# vehicle stays out). Referenced by _install_dry_run_guard, which admits this exact string.
# Use as: _DND_RECALL_QUERY.format(database=database)
_DND_RECALL_QUERY = (
    "SELECT rvs.vin, rvs.campaign_id, rc.do_not_drive"
    " FROM {database}.recall_vehicle_status rvs"
    " JOIN {database}.recall_campaigns_received rc ON rvs.campaign_id = rc.campaign_id"
    " WHERE rvs.remedied IS DISTINCT FROM TRUE"
    " AND rc.do_not_drive IS DISTINCT FROM FALSE"
)
_DND_RECALL_COLUMNS = ['vin', 'campaign_id', 'do_not_drive']
_DND_RECALL_TIMEOUT_S = 120.0

# Add handler dir once at import time so tests can patch vehicle_cert_provision
_HANDLER_DIR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 '..', '..', 'modules', 'cms_ui', 'source',
                 'handlers', 'main_api'))
if _HANDLER_DIR not in sys.path:
    sys.path.insert(0, _HANDLER_DIR)

# Add services dir for simulation.live_tier imports
_SERVICES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              '..', '..', 'services')
if _SERVICES_DIR not in sys.path:
    sys.path.insert(0, _SERVICES_DIR)



def _is_p0_code(code):
    """True if ``code`` is an AVX P0 code: exact, or bare ('B0001' matches 'B0001_FIRE')."""
    from simulation.live_tier import planner as _planner
    return (code in _planner.P0_EXCLUDED_CODES
            or code in frozenset(c.split('_')[0] for c in _planner.P0_EXCLUDED_CODES))


def p0_codes_in_fault_state(fault_state):
    """Sorted, de-duplicated, upper-cased P0 codes in a vehicle item's stored ``faultState``.

    ``faultState`` is what ``PUT /api/simulation/vehicle/{id}/faults`` writes and what
    the vehicle-ecu sidecar puts on the bus: ``{"ecus": {"<label>": {"req", "resp",
    "dtcs": [code, ...]}}, "eventIds": [...], ...}``. Codes are read from each ECU's
    ``dtcs`` only (``eventIds`` are catalog ids), stripped and upper-cased (the bus
    encodes ``c1234`` as C1234). Shapes the sidecar drops (faultState or ``ecus`` not a
    map, an entry not a map, ``dtcs`` not a list, non-string codes) put nothing on the
    bus and yield nothing.

    Deliberately looser than the sidecar in three ways, all of which can only over-count
    and so only ever skip a car: its caps (9 ECUs, 10 codes per ECU) are not applied, an
    entry with no ``req``/``resp`` (which the sidecar drops) is still counted, and codes
    are stripped (the encoder rejects a padded code). Don't "fix" this by copying only
    some of the sidecar's rules.

    A FleetWise car gets an ACTIVE dtc-history row for a stored fault only ~1-2 min
    after its agent task starts, so the roster's A2a reads this (``stored_p0_codes``).
    The STOP-P0 rule counts it too; its check is the vehicle-data spec's
    ``g7run/76c-stopp0.py`` (CMS issue ``issues/2026-10-30-uds-dtc-path/``,
    ``f2-handoff.md``).
    """
    if not isinstance(fault_state, dict):
        return []
    ecus = fault_state.get('ecus')
    if not isinstance(ecus, dict):
        return []
    found = set()
    for entry in ecus.values():
        dtcs = entry.get('dtcs') if isinstance(entry, dict) else None
        if not isinstance(dtcs, list):
            continue
        found.update(n for n in (c.strip().upper() for c in dtcs if isinstance(c, str))
                     if _is_p0_code(n))
    return sorted(found)


def stored_p0_codes(ddb, stage, vehicle_id):
    """P0 codes in ``vehicle_id``'s stored ``faultState`` (consistent read).

    ``ddb`` is a boto3 DynamoDB resource. A read error raises RuntimeError naming the
    vehicles table, so callers can tell "could not verify" from "no stored P0".
    """
    try:
        item = ddb.Table(f'cms-{stage}-storage-vehicles').get_item(
            Key={'vehicleId': vehicle_id},
            ProjectionExpression='faultState',
            ConsistentRead=True,
        ).get('Item') or {}
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f'vehicles table unreadable for {vehicle_id}: {type(exc).__name__}: {exc}'
        ) from exc
    return p0_codes_in_fault_state(item.get('faultState'))


def _check_eligibility(session, stage, vehicle, *, dnd_recalls, campaigns_table=None):
    """Return a reason string if the vehicle must not join/stay in the tier, None if eligible.

    Checks (in order):
      A1. FWE: fweProvisioned while planner.FWE_LIVE_DRIVES_ENABLED is False.
      A2a. Any ACTIVE P0 DTC code (exact or bare-prefix match against P0_EXCLUDED_CODES),
           then any P0 code in the vehicle's stored ``faultState`` (consistent read of
           the vehicles table; a FleetWise car's dtc-history row lags its agent start).
      A2b. Any open grounding: the dispatcher's rule (live_tier.groundings_reader:
           openFleetId present, or no returnedAt), so the roster never keeps a vehicle
           whose every drive the dispatcher would skip.
      A2c. Any open do-not-drive recall on the vehicle's VIN. ``dnd_recalls`` is
           _open_dnd_recalls()'s {vin: [campaign, ...]}, read once per run; an exception
           in its place (the read failed) is raised, as is a vehicle with no VIN.
      A3. When FWE_LIVE_DRIVES_ENABLED is True: the vehicle must have a certificate AND
          a RUNNING campaign (VIN, fleet, or 'all' target) must cover it.
          No certificate → returns a reason string.
          Campaign table error → RAISES (A4 keeps an existing car; refuses a new one).

    Raises DynamoDB exceptions on read failure so callers distinguish 'ineligible'
    from 'could not verify'.  Reads only; uses ProjectionExpression throughout.

    Parameters
    ----------
    campaigns_table: DynamoDB Table resource for the campaigns table
        (``cms-{stage}-campaigns``).  Required when FWE_LIVE_DRIVES_ENABLED is True.
        If not supplied but FWE_LIVE_DRIVES_ENABLED is True, the A3 check builds it
        from ``session`` + ``stage``.
    """
    from simulation.live_tier import planner as _planner
    from boto3.dynamodb.conditions import Key as _K

    # A1: FWE flag — read at call time (not at import), per spec
    if vehicle.get('fweProvisioned') and not _planner.FWE_LIVE_DRIVES_ENABLED:
        return 'FWE vehicle; FWE drives are off, so ADP keeps generating its history'

    ddb = session.resource('dynamodb')
    vid = vehicle['vehicleId']

    # A2a: active P0 DTC codes
    # Bare-code match: 'B0001' matches 'B0001_FIRE' (first segment before '_').
    dtc_tbl = ddb.Table(f'cms-{stage}-storage-dtc-history')
    active_p0: list = []
    kw: dict = {
        'KeyConditionExpression': _K('vehicleId').eq(vid),
        'ProjectionExpression': 'code, #st',
        'ExpressionAttributeNames': {'#st': 'status'},
    }
    while True:
        resp = dtc_tbl.query(**kw)
        for row in resp.get('Items', []):
            if row.get('status') == 'ACTIVE':
                code = str(row.get('code', ''))
                if _is_p0_code(code):
                    active_p0.append(code)
        if not resp.get('LastEvaluatedKey'):
            break
        kw['ExclusiveStartKey'] = resp['LastEvaluatedKey']
    if active_p0:
        return f'active P0 code(s) {" ".join(sorted(active_p0))}'

    # A2a (stored fault): a P0 code in faultState that no agent has reported yet.
    # A read error raises (A4: keep an existing car, refuse a new one).
    stored_p0 = stored_p0_codes(ddb, stage, vid)
    if stored_p0:
        return (f'stored P0 fault(s) {" ".join(stored_p0)} in faultState '
                '(not yet reported to dtc-history)')

    # A2b: open groundings, by the dispatcher's own rule (all pages, consistent read)
    from simulation.live_tier.groundings_reader import open_grounding_ids
    open_ids = open_grounding_ids(ddb.Table(f'cms-{stage}-storage-vehicle-groundings'), vid)
    if open_ids:
        return f'open grounding {" ".join(open_ids)}'

    # A2c: open do-not-drive recalls on the VIN (read once per run by run())
    if isinstance(dnd_recalls, BaseException):
        raise dnd_recalls
    vin = vehicle.get('vin')
    if not isinstance(vin, str) or not vin:
        raise ValueError(f'{vid}: no VIN, so its do-not-drive recalls cannot be checked')
    campaigns_dnd = dnd_recalls.get(vin)
    if campaigns_dnd:
        return f'open do-not-drive recall {", ".join(campaigns_dnd)}'

    # A3: FleetWise-only check (task 5.3, decisions.md 2026-10-22)
    # Campaign check only runs when campaigns_table is explicitly provided.
    # Cert check: FWE campaigns can only collect from IoT-provisioned vehicles.
    # A car with no certificate cannot participate; mode would be 'mqtt_direct'
    # which is not valid on the FWE-only live tier (decisions.md 2026-10-22).
    # The cert check uses fweProvisioned (pre-existing cert) first; only queries
    # the cert table when fweProvisioned=False (covers roster-minted certs, where
    # fweProvisioned=False even though a cert row exists).
    if _planner.FWE_LIVE_DRIVES_ENABLED and campaigns_table is not None:
        from _lib.campaign_coverage import covers_vin as _covers_vin  # noqa: PLC0415

        # Cert check: refuse cars with no IoT certificate at all.
        _has_cert = bool(vehicle.get('fweProvisioned'))
        if not _has_cert:
            # fweProvisioned=False: check cert table directly (includes roster-minted certs).
            cert_tbl = ddb.Table(f'cms-{stage}-storage-vehicle-certificates')
            try:
                _has_cert = bool(
                    cert_tbl.get_item(
                        Key={'vehicleId': vid},
                        ProjectionExpression='vehicleId',
                    ).get('Item')
                )
            except Exception as _cert_exc:  # noqa: BLE001
                # A4: cert table unreadable → raise so the caller keeps existing
                # cars and refuses new ones (fail closed per Fix Group L1 "Roster").
                # M15c/M15d: both mutants (has-cert=True on error; bare raise) are
                # unpinned without this raise; the tests in test_roster_probe.py pin
                # the raise direction.
                raise RuntimeError(
                    f'certificate table unreadable for {vid}: '
                    f'{type(_cert_exc).__name__}: {_cert_exc}'
                ) from _cert_exc
        if not _has_cert:
            return f'no FWE certificate for {vid} (live tier is FWE-only)'

        # Campaign check: a RUNNING campaign must cover this vehicle.
        # covers_vin returns True / False / None (None = error → raise per A4 pattern).
        covered = _covers_vin(vin, vehicle.get('fleetId', ''), campaigns_table)
        if covered is None:
            # Table error (throttle, etc.): RAISE so A4 caller keeps existing cars
            # and refuses new ones rather than admitting unverified.
            raise RuntimeError(
                f'campaign coverage for {vin} could not be verified '
                '(DynamoDB error on campaigns table)'
            )
        if not covered:
            return f'no running campaign covers {vin} (vehicle, fleet, or all target required)'

        # A5: no FWE car without a snapshot odometer reading.
        # The planner falls back to 50,000 mi when the snapshot has no odometer;
        # that default would pollute ADP's telematics history for every live car.
        # Group 7 runs the snapshot job (7.4) before switching cars to FWE (7.6),
        # so by the time a car is eligible for admission the snapshot should exist.
        # A read error → raise (A4: keep existing, refuse new).
        snap_tbl = ddb.Table(f'cms-{stage}-storage-vehicle-snapshot')
        try:
            snap_item = snap_tbl.get_item(
                Key={'vehicleId': vid},
                ProjectionExpression='odometer',
            ).get('Item')
        except Exception as _snap_exc:  # noqa: BLE001
            raise RuntimeError(
                f'snapshot table unreadable for {vid}: '
                f'{type(_snap_exc).__name__}: {_snap_exc}'
            ) from _snap_exc
        odo = (snap_item or {}).get('odometer') or {}
        from decimal import Decimal as _Decimal_A5  # noqa: PLC0415
        if not isinstance(odo.get('value'), (int, float, _Decimal_A5)):
            return (
                f'no snapshot odometer for {vid} '
                '(live FWE cars must not run from the 50,000 mi planner default; '
                'ensure the snapshot job ran before switching to FWE)'
            )

    return None


def _open_dnd_recalls(session, stage, *, _clock=None, _sleep=None):
    """Return {vin: [campaign, ...]} for every VIN with an open do-not-drive recall.

    One Athena query (_DND_RECALL_QUERY) in ADP's region through the Fleet Intelligence
    workgroup, every result page. A campaign whose do_not_drive is NULL is listed as
    '<id> (do-not-drive flag unreadable)', so its vehicles stay out. Raises on any failure
    (query FAILED/CANCELLED, no result in _DND_RECALL_TIMEOUT_S, a result shape other than
    _DND_RECALL_COLUMNS, an unexpected flag value): the roster then treats every vehicle's
    check as failed, and adds none.
    """
    import importlib.util as _ilu, pathlib, time as _t
    clock = _clock or _t.monotonic
    sleep = _sleep or _t.sleep
    _nm_path = (pathlib.Path(__file__).parent.parent
                / 'stacks' / '_fleet_intelligence_naming.py')
    _spec = _ilu.spec_from_file_location('_fleet_intelligence_naming', str(_nm_path))
    _nm = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_nm)          # type: ignore[union-attr]
    database = f'adp_{stage}_fleet_recall'
    athena = session.client('athena', region_name='us-east-1')
    exec_id = athena.start_query_execution(
        QueryString=_DND_RECALL_QUERY.format(database=database),
        QueryExecutionContext={'Database': database},
        WorkGroup=_nm.workgroup_name(stage),
    )['QueryExecutionId']
    deadline = clock() + _DND_RECALL_TIMEOUT_S
    while True:
        status = athena.get_query_execution(QueryExecutionId=exec_id)['QueryExecution']['Status']
        state = status['State']
        if state == 'SUCCEEDED':
            break
        if state in ('FAILED', 'CANCELLED'):
            raise RuntimeError(f'do-not-drive recall query {state}: '
                               f'{status.get("StateChangeReason", "")}')
        if clock() >= deadline:
            raise RuntimeError(f'do-not-drive recall query not done in {_DND_RECALL_TIMEOUT_S:.0f} s')
        sleep(0.5)
    out: dict = {}
    nxt, first, saw_header = None, True, False
    while True:
        kw = {'QueryExecutionId': exec_id, 'MaxResults': 1000}
        if nxt:
            kw['NextToken'] = nxt
        page = athena.get_query_results(**kw)
        rows = page.get('ResultSet', {}).get('Rows', [])
        for i, row in enumerate(rows):
            data = [d.get('VarCharValue') for d in row.get('Data', [])]
            if first and i == 0:
                if data != _DND_RECALL_COLUMNS:
                    raise RuntimeError(f'do-not-drive recall result columns {data!r}')
                saw_header = True
                continue
            vin, cid, dnd = (data + [None, None, None])[:3]
            if not vin or not cid:
                continue
            if dnd == 'true':
                label = cid
            elif dnd is None:
                label = f'{cid} (do-not-drive flag unreadable)'
            elif dnd == 'false':
                continue        # the query excludes FALSE; never treat it as open
            else:
                raise RuntimeError(f'do-not-drive recall {cid}: flag {dnd!r}')
            labels = out.setdefault(vin, [])
            if label not in labels:
                labels.append(label)
        first = False
        nxt = page.get('NextToken')
        if not nxt:
            break
    if not saw_header:
        raise RuntimeError('do-not-drive recall result columns missing (no header row)')
    return {vin: sorted(labels) for vin, labels in out.items()}


def rank_key(vehicle, *, seed_key=RANK_SALT, booked_share=None):
    fwe_not = not vehicle.get('fweProvisioned', False)
    share = -(booked_share.get(vehicle.get('locationId', ''), 0) if booked_share else 0)
    digest = hashlib.sha256(f"{vehicle.get('vehicleId','')}|{seed_key}".encode()).hexdigest()
    return (fwe_not, share, digest)


def rank_vehicles(vehicles, n, *, seed_key=RANK_SALT, booked_share=None):
    return sorted(vehicles, key=lambda v: rank_key(v, seed_key=seed_key, booked_share=booked_share))[:n]



def check_interval_overlap(*, existing, proposed):
    """True (or message) if proposed overlaps an existing live interval.

    Works with both roster-shaped items (source/kind fields) and coverage
    table rows (source encoded as the leading segment of coverageKey SK).
    """
    ps  = proposed.get('source', '')
    pf  = proposed.get('fromDate', '')
    pu  = proposed.get('untilDate') or None
    from _lib.record_coverage import KINDS_BY_SOURCE as _K2S
    prop_kinds = _K2S.get(ps, frozenset())
    if not prop_kinds:
        return False
    for item in existing:
        # Extract source: prefer explicit 'source' field, fall back to coverageKey prefix
        item_src = item.get('source', '') or str(item.get('coverageKey', '')).split('#', 1)[0]
        shared = prop_kinds & _K2S.get(item_src, frozenset())
        if not shared:
            continue
        uf = item.get('fromDate', '')
        uu = item.get('untilDate') or None
        if (pu is None or str(uf) < str(pu)) and (uu is None or str(pf) < str(uu)):
            return True
    return False



def build_removal_actions(vehicle, *, removal_date=None, minted_by_roster=True):
    """Ordered action list for removing a vehicle; retire/secret only when minted_by_roster."""
    d = removal_date or datetime.date.today().isoformat()
    vid = vehicle.get('vehicleId')
    # The interval closes first and the closing session is keyed to the date it
    # actually closed at, so a re-run on any later day writes no second session (F5).
    acts = [{'kind': 'interval_close', 'vehicleId': vid, 'date': d},
            {'kind': 'closing_depot_session', 'vehicleId': vid, 'date': d}]
    if minted_by_roster:
        acts.append({'kind': 'retire_certificate', 'vehicleId': vid})
        acts.append({'kind': 'schedule_secret_deletion', 'vehicleId': vid})
    acts.append({'kind': 'roster_entry_delete', 'vehicleId': vid})
    return acts



# Every AWS operation a dry run makes (discover, the frozen ranking, booked_share's
# Athena reads), plus credential acquisition for an assumed-role profile.
_DRY_RUN_OPS = frozenset({
    ('dynamodb', 'Query'), ('dynamodb', 'GetItem'), ('dynamodb', 'BatchGetItem'),
    ('athena', 'GetQueryExecution'), ('athena', 'GetQueryResults'),
    ('sts', 'GetCallerIdentity'), ('sts', 'AssumeRole'), ('sts', 'AssumeRoleWithWebIdentity'),
})


def _check_agent_interval(rec_tbl, vehicle_id: str, from_date: str):
    """Return skip reason if *vehicle_id* has an ``agent`` coverage interval that
    holds a day on or after *from_date* (the add's effective start date).

    Specifically, skip when the interval is open (``untilDate`` absent) OR when
    ``untilDate > from_date``  — i.e. the interval still covers the add date or
    later.  An interval whose ``untilDate == from_date`` ends exactly on that day
    (exclusive), so it does NOT hold the add day and is not skipped.

    A ``live`` interval (which also covers ``faults``) would raise an OverlapError
    from I4 (spec § D9).  This check surfaces the conflict as a named skip so
    OverlapError never reaches the run.

    Returns a non-empty string (the reason) or None.
    """
    from _lib import record_coverage as _rc  # noqa: PLC0415
    for item in _rc.read_intervals(rec_tbl, vehicle_id):
        if not str(item.get(_rc.SK, '')).startswith('agent#'):
            continue
        agent_from = item.get('fromDate', '')
        agent_until = item.get('untilDate')
        # Skip when open, or when the interval still holds the add date or later.
        if agent_until is None or (from_date and str(agent_until) > str(from_date)):
            return (f'agent interval from {agent_from} '
                    '(agent-only faults coverage; cannot add to live tier while the '
                    'agent interval covers the add date)')
    return None


def _install_dry_run_guard(session, stage):
    """Register a before-call guard on *session* that refuses writes.

    Session-level guard: covers all calls made through this session.
    Note (deviation from ruling 8): the process-level guard is not installed
    because it would block Athena StartQueryExecution which is deliberately
    allowed for the exact _BOOKED_SHARE_QUERY + pinned workgroup. The session
    guard is the enforcement boundary; helpers that build their own clients
    are out of scope for this single-session dry run.

    Allowed: exactly the operations in _DRY_RUN_OPS (the reads the dry run makes, and
    credential acquisition). A name prefix is no allowlist: GetSecretValue and many
    read-shaped names would pass one (security review c1 W1).
    Allowed: athena StartQueryExecution ONLY when its QueryString equals
    _BOOKED_SHARE_QUERY.format(database=...) or _DND_RECALL_QUERY.format(database=...)
    exactly AND WorkGroup is the pinned CMS workgroup for this stage (checked via
    before-parameter-build).
    Everything else raises ReadOnlyViolation before the request is sent.
    """
    import importlib.util as _ilu, pathlib
    from readonly_guard import ReadOnlyViolation
    _nm_path = (pathlib.Path(__file__).parent.parent
                / 'stacks' / '_fleet_intelligence_naming.py')
    _spec = _ilu.spec_from_file_location('_fleet_intelligence_naming', str(_nm_path))
    _nm   = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_nm)           # type: ignore[union-attr]
    expected_workgroup = _nm.workgroup_name(stage)
    expected_queries   = {
        _BOOKED_SHARE_QUERY.format(database=f'adp_{stage}_fleet_rebalance'),
        _DND_RECALL_QUERY.format(database=f'adp_{stage}_fleet_recall'),
    }

    def _before_call(model, **_kw):
        name = model.name
        svc  = model.service_model.service_name
        if svc == 'athena' and name == 'StartQueryExecution':
            return  # parameter check handled by _athena_sqa below
        if (svc, name) in _DRY_RUN_OPS:
            return
        raise ReadOnlyViolation(f'dry run refused {svc}:{name}')

    def _athena_sqa(params, **_kw):
        qs = params.get('QueryString', '')
        wg = params.get('WorkGroup', '')
        if qs not in expected_queries:
            raise ReadOnlyViolation(
                'dry run refused athena:StartQueryExecution — '
                'QueryString is not one of the roster\'s two read queries')
        if wg != expected_workgroup:
            raise ReadOnlyViolation(
                f'dry run refused athena:StartQueryExecution — '
                f'WorkGroup {wg!r} != {expected_workgroup!r}')

    session.events.register('before-call.*.*', _before_call,
                            unique_id='roster-dry-run-before-call')
    session.events.register('before-parameter-build.athena.StartQueryExecution',
                            _athena_sqa,
                            unique_id='roster-dry-run-athena-sqa')


def booked_share(session, stage, *, fleet_vehicles=None, window_days=30):
    """Return {locationId: share} from Athena; {} on any error.

    share = fulfilled_booking_hours / (CMS_vehicles_at_location × window_hours).
    Vehicle counts come from fleet_vehicles (the discover() output).
    Runs one Athena query per demo fleet (fleet_id = ? parameter).
    Workgroup pinned from _fleet_intelligence_naming; ExecutionParameters
    are single-quoted per the Athena prepared-statement convention.
    """
    if not fleet_vehicles:
        return {}
    import importlib.util as _ilu, pathlib, time as _t, datetime as _dt
    _nm_path = (pathlib.Path(__file__).parent.parent
                / 'stacks' / '_fleet_intelligence_naming.py')
    _spec = _ilu.spec_from_file_location('_fleet_intelligence_naming', str(_nm_path))
    _nm = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_nm)          # type: ignore[union-attr]
    workgroup = _nm.workgroup_name(stage)
    database  = f'adp_{stage}_fleet_rebalance'
    athena    = session.client('athena', region_name='us-east-1')
    cutoff    = (_dt.date.today() - _dt.timedelta(days=window_days)).isoformat()
    query = _BOOKED_SHARE_QUERY.format(database=database)

    # Count CMS vehicles per location from discover() output
    vehicles_per_loc: dict = {}
    for vlist in fleet_vehicles.values():
        for v in vlist:
            loc = v.get('locationId', '')
            if loc:
                vehicles_per_loc[loc] = vehicles_per_loc.get(loc, 0) + 1

    loc_hours: dict = {}  # {locationId: total_hours}

    def _run_fleet(fleet_id: str) -> bool:
        """Run one fleet query; return False (failure) to signal {} on any error."""
        try:
            resp    = athena.start_query_execution(
                QueryString=query,
                QueryExecutionContext={'Database': database},
                WorkGroup=workgroup,
                ExecutionParameters=[f"'{fleet_id}'", f"'{cutoff}'"],
            )
            exec_id = resp['QueryExecutionId']
            while True:
                state = (athena.get_query_execution(QueryExecutionId=exec_id)
                         ['QueryExecution']['Status']['State'])
                if state in ('SUCCEEDED', 'FAILED', 'CANCELLED'):
                    break
                _t.sleep(0.5)
            if state != 'SUCCEEDED':
                return False
            cols, nxt = None, None
            while True:
                kw = {'QueryExecutionId': exec_id, 'MaxResults': 1000}
                if nxt:
                    kw['NextToken'] = nxt
                page = athena.get_query_results(**kw)
                rs   = page.get('ResultSet', {})
                if cols is None:
                    cols = [c['Label'] for c in
                            rs.get('ResultSetMetadata', {}).get('ColumnInfo', [])]
                for row in rs.get('Rows', []):
                    data = [d.get('VarCharValue', '') for d in row.get('Data', [])]
                    if cols and data and data[0] == cols[0]:
                        continue
                    r = dict(zip(cols or [], data))
                    loc = r.get('location_id', '')
                    try:
                        h = float(r.get('hours') or 0)
                        loc_hours[loc] = loc_hours.get(loc, 0.0) + h
                    except (TypeError, ValueError):
                        pass
                nxt = page.get('NextToken')
                if not nxt:
                    break
            return True
        except Exception:
            return False  # any exception → caller returns {}

    for fleet_id in fleet_vehicles:
        if not _run_fleet(fleet_id):
            return {}  # {} on any error, not partial results (W1)

    if not loc_hours:
        return {}
    window_h = window_days * 24
    return {
        loc: h / (vehicles_per_loc.get(loc, 1) * window_h)
        for loc, h in loc_hours.items()
        if loc in vehicles_per_loc and window_h > 0
    }


def discover(session, stage):
    """Return {fleetId: [vehicle_dict, ...]} for each demo fleet.

    Each dict: vehicleId, fleetId, vin, locationId, fuelType, batteryCapacityKwh,
    fweProvisioned.
    vin/locationId/fuelType/batteryCapacityKwh from cms-{stage}-storage-vehicles (BatchGetItem,
    paged over UnprocessedKeys). Enrollment rows carry only PK, SK, fleetId, vehicleId, enrolledAt.
    fweProvisioned = cert row exists AND the roster did NOT mint it.
    """
    from boto3.dynamodb.conditions import Key
    ddb          = session.resource('dynamodb')
    enrollment   = ddb.Table(f'cms-{stage}-storage-fleet-enrollment')
    certs        = ddb.Table(f'cms-{stage}-storage-vehicle-certificates')
    plan         = ddb.Table(f'cms-{stage}-storage-live-plan')
    veh_tbl_name = f'cms-{stage}-storage-vehicles'

    # Load roster once to check mintedByRoster per vehicleId
    roster: dict = {}
    kw: dict = {'KeyConditionExpression': Key('planDate').eq('roster')}
    while True:
        resp = plan.query(**kw)
        for row in resp.get('Items', []):
            sk = row.get('sk', '')
            if sk and not sk.startswith('#'):
                roster[sk] = row
        if not resp.get('LastEvaluatedKey'):
            break
        kw['ExclusiveStartKey'] = resp['LastEvaluatedKey']

    result: dict = {}
    for fleet_id in DEMO_FLEETS:
        # Step 1: collect vehicleIds from enrollment (PK/SK/fleetId/vehicleId/enrolledAt only)
        vehicle_ids: list = []
        kw2: dict = {'KeyConditionExpression': Key('PK').eq(f'FLEET#{fleet_id}')}
        while True:
            resp2 = enrollment.query(**kw2)
            for item in resp2.get('Items', []):
                raw_sk = str(item.get('SK', ''))
                vid = (raw_sk[len('VEHICLE#'):]
                       if raw_sk.startswith('VEHICLE#')
                       else item.get('vehicleId', ''))
                if vid:
                    vehicle_ids.append(vid)
            if not resp2.get('LastEvaluatedKey'):
                break
            kw2['ExclusiveStartKey'] = resp2['LastEvaluatedKey']

        # Step 2: BatchGetItem on vehicles table for vin, locationId, fuelType, batteryCapacityKwh
        veh_attrs: dict = {}   # {vehicleId: vehicle_row}
        pending = [{'vehicleId': vid} for vid in vehicle_ids]
        while pending:
            batch, pending = pending[:100], pending[100:]
            remaining = batch
            while remaining:
                resp3 = ddb.batch_get_item(
                    RequestItems={veh_tbl_name: {'Keys': remaining}}
                )
                for row in resp3.get('Responses', {}).get(veh_tbl_name, []):
                    v = row.get('vehicleId', '')
                    if v:
                        veh_attrs[v] = row
                remaining = (
                    resp3.get('UnprocessedKeys', {})
                         .get(veh_tbl_name, {}).get('Keys', [])
                )

        # Step 3: build vehicle dicts merging enrollment ids with vehicles table attrs
        vehicles: list = []
        for vid in vehicle_ids:
            va = veh_attrs.get(vid, {})
            has_cert = bool(certs.get_item(Key={'vehicleId': vid}).get('Item'))
            minted   = bool(roster.get(vid, {}).get('mintedByRoster', False))
            vehicles.append({
                'vehicleId':          vid,
                # A3's campaign check reads the fleet target (fleet:<fleetId>) from this
                # field; without it a fleet-wide campaign never covered a car (cycle 2).
                'fleetId':            fleet_id,
                'vin':                va.get('vin', ''),
                'locationId':         va.get('locationId', ''),
                'fuelType':           va.get('fuelType', ''),
                'batteryCapacityKwh': float(va.get('batteryCapacityKwh') or 75.0),
                'fweProvisioned':     has_cert and not minted,
            })
        result[fleet_id] = vehicles
    return result


def _load_ranking(plan_table):
    """Return stored {fleetId: [vehicleId, ...]} or None if absent.

    Raises DynamoDB exceptions so a throttle or denied GetItem does not
    silently re-freeze the ranking (W1).
    """
    resp = plan_table.get_item(Key={'planDate': 'roster-meta', 'sk': _RANKING_SK})
    item = resp.get('Item')
    return dict(item['ranking']) if item and 'ranking' in item else None


def _save_ranking(plan_table, ranking):
    """Persist frozen ranking exactly once; raises ConditionalCheckFailedException
    if a ranking is already stored (prevents re-freeze on a re-run) (W1)."""
    from boto3.dynamodb.conditions import Attr
    plan_table.put_item(
        Item={
            'planDate':  'roster-meta',
            'sk':        _RANKING_SK,
            'ranking':   ranking,
            'stored_at': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        },
        ConditionExpression=Attr('sk').not_exists(),
    )


# ── Pause / resume (the whole tier) ───────────────────────────────────────────
#
# --pause takes every vehicle out (the removal path: interval closed at --date, closing
# session, a roster-minted certificate retired, the row deleted) and adds none. It first
# writes a marker, so a pause that stops part-way still stops later runs from refilling
# the tier: while the marker exists every run but --pause / --resume is refused. The
# planner and the dispatcher read coverage, not the marker, so a vehicle without an open
# live interval gets no plan and no drive. --resume clears the marker and adds the tier
# back (new certificates, new intervals from --date).

_PAUSE_KEY = {'planDate': 'roster-meta', 'sk': '#paused'}


def _load_pause(plan_table):
    """The pause marker, or None. A failed read raises: a run never guesses "not paused"."""
    item = plan_table.get_item(Key=dict(_PAUSE_KEY), ConsistentRead=True).get('Item')
    return dict(item) if isinstance(item, dict) else None


def _save_pause(plan_table, pause_date):
    """Write the marker once; a re-run of the same pause keeps the first one."""
    from boto3.dynamodb.conditions import Attr
    plan_table.put_item(
        Item=dict(_PAUSE_KEY, pauseDate=pause_date, pausedAt=_now_naive_iso(),
                  writer=_WRITER, writerVersion=_WRITER_VERSION),
        ConditionExpression=Attr('sk').not_exists())


def _clear_pause(plan_table, pause):
    """Delete the marker read at the start of this run (fails if it changed since)."""
    from boto3.dynamodb.conditions import Attr
    plan_table.delete_item(
        Key=dict(_PAUSE_KEY),
        ConditionExpression=Attr('pausedAt').eq(pause.get('pausedAt'))
        & Attr('pauseDate').eq(pause.get('pauseDate')))


def _roster_rows(plan_table):
    """{vehicleId: row} for every roster row ('live' and 'provisioning'), all pages."""
    from boto3.dynamodb.conditions import Key
    rows: dict = {}
    kw: dict = {'KeyConditionExpression': Key('planDate').eq('roster'), 'ConsistentRead': True}
    while True:
        resp = plan_table.query(**kw)
        for row in resp.get('Items', []):
            sk = row.get('sk', '')
            if sk and not sk.startswith('#'):
                rows[sk] = row
        if not resp.get('LastEvaluatedKey'):
            break
        kw['ExclusiveStartKey'] = resp['LastEvaluatedKey']
    return rows


def _live_from(rc, rec_tbl, vehicle_id, day):
    """The vehicle's live intervals that hold any day on or after *day*."""
    return [r for r in rc.read_intervals(rec_tbl, vehicle_id)
            if str(r.get(rc.SK, '')).startswith('live#')
            and (r.get('untilDate') is None or str(r['untilDate']) > day)]


def _interval_text(rc, iv):
    end = 'open' if iv.get('untilDate') is None else f'ends {iv.get("untilDate")}'
    return f'{iv.get(rc.SK)} ({end}, writer {iv.get("writer")})'


def _pause_refusal(pause):
    return (f'REFUSED: the live tier is paused from {pause.get("pauseDate")} '
            f'(marked {pause.get("pausedAt")}). Run --resume to bring it back, or '
            f'--pause --apply --date {pause.get("pauseDate")} to finish an unfinished pause.')


def _run_pause(args, session, ddb, plan_tbl, pause):
    """--pause: remove every roster vehicle, add none; exits (0 done, 1 not done, 2 refused)."""
    from _lib import record_coverage as _rc
    if pause is not None and str(pause.get('pauseDate')) != args.date:
        print(f'REFUSED: the tier was paused from {pause.get("pauseDate")}; '
              f're-run with --date {pause.get("pauseDate")} to finish that pause.',
              file=sys.stderr)
        sys.exit(2)
    rec_tbl = ddb.Table(f'cms-{args.stage}-storage-record-coverage')
    rows = _roster_rows(plan_tbl)
    # A vehicle added on or after --date has no live day before it: its interval can't end
    # on its first day (close_interval refuses), so its removal would fail on every re-run
    # while the marker pins the date. Refuse before the marker is written (review c1 C1).
    late = sorted(vid for vid, r in rows.items() if str(r.get('addedAt') or '') >= args.date)
    if late:
        latest = max(str(rows[vid].get('addedAt')) for vid in late)
        msg = (f'REFUSED: a pause from {args.date} would leave no live day to close for '
               + ', '.join(f'{vid} (added {rows[vid].get("addedAt")})' for vid in late)
               + f'. Nothing was written. Pause from a date after {latest}.')
        if pause is not None:
            # Only a roster run during the pause adds a row after its marker; no command
            # can finish this pause, so name the way out (review c2).
            msg += (f' The tier is already marked paused from {pause.get("pauseDate")}, so '
                    f'first delete that marker by hand (planDate={_PAUSE_KEY["planDate"]}, '
                    f'sk={_PAUSE_KEY["sk"]} in cms-{args.stage}-storage-live-plan).')
        print(msg, file=sys.stderr)
        sys.exit(2)
    # Every demo-fleet vehicle is checked too, so a live interval with no roster row (which
    # no removal can reach) is reported, not missed.
    fleet_vehicles = discover(session, args.stage)
    candidates = sorted(set(rows) | {v['vehicleId'] for vl in fleet_vehicles.values()
                                     for v in vl})
    errors = 0
    if not args.apply:
        print(f'pause from {args.date} (dry run): {len(rows)} roster vehicle(s) would be '
              'removed, none added')
        for vid in sorted(rows):
            r = rows[vid]
            print(f'  {vid} {r.get("fleetId")} state={r.get("state")} '
                  f'addedAt={r.get("addedAt")}')
        # The same rule as --apply's final check: a removal closes only the vehicle's own
        # interval, and only while it is open (review c1 W1).
        for vid in candidates:
            own = f'live#{rows[vid].get("addedAt")}' if vid in rows else None
            for iv in _live_from(_rc, rec_tbl, vid, args.date):
                if str(iv.get(_rc.SK)) == own and iv.get('untilDate') is None:
                    continue
                print(f'[!] {vid}: live interval {_interval_text(_rc, iv)} holds days from '
                      f'{args.date}, and the pause would not close it')
                errors += 1
        sys.exit(1 if errors else 0)

    if pause is None:
        _save_pause(plan_tbl, args.date)
        print(f'marked the tier paused from {args.date}')
    else:
        print(f'the tier is already marked paused from {args.date}; finishing the pause')
    removed = 0
    for vid in sorted(rows):
        try:
            _execute_removal(session, args.stage, vid, rows[vid], args.date, plan_tbl, ddb)
            removed += 1
        except Exception as exc:
            print(f'[!] {vid}: {type(exc).__name__}: {exc}')
            errors += 1
    still_live = 0
    for vid in candidates:
        for iv in _live_from(_rc, rec_tbl, vid, args.date):
            print(f'[!] {vid}: live interval {_interval_text(_rc, iv)} still holds days from '
                  f'{args.date}')
            still_live += 1
    print(f'paused from {args.date}: removed {removed} of {len(rows)}; '
          f'{still_live} live interval(s) still hold days from {args.date}')
    sys.exit(1 if errors or still_live else 0)


_HELP_EPILOG = """\
Without --apply this is a dry run: it reads, prints each fleet's planned vehicles and
modes, writes nothing, and exits 1 when a fleet would be short (the size gate).

Removing a vehicle: --remove lasts for that one run only. The ranking is fixed, so the
next run without --remove adds the vehicle back if it still ranks inside its fleet's
size (with a new certificate and a new interval). To keep a vehicle out, pass
--remove VEHICLE_ID on every roster run, or lower --size.

Pausing the tier: --pause removes every vehicle (each live interval closes at --date)
and adds none. Until --resume, every other run is refused (exit 2). --resume adds the
tier back at --size, with new certificates and new intervals from --date.
"""


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog='live_tier_roster',
        description='Choose, add and remove the CMS live tier\'s simulated vehicles.',
        epilog=_HELP_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--size', type=int, choices=list(SIZE_SPLIT), default=25,
                   help='live-tier size step (default 25, the only approved step; '
                        '50, 100 and 200 are refused)')
    p.add_argument('--apply', action='store_true',
                   help='write: mint, open intervals, remove (default: dry run)')
    p.add_argument('--stage', choices=['staging'], default='staging')
    p.add_argument('--account-id', dest='account_id',
                   help='required with --apply; must match the caller\'s account')
    p.add_argument('--region', default='us-west-2')
    p.add_argument('--date', default=datetime.date.today().isoformat())
    p.add_argument('--remove', metavar='VEHICLE_ID', action='append', default=[],
                   help='take this vehicle out of the tier on this run only (repeatable); '
                        'pass it on every run to keep the vehicle out')
    p.add_argument('--switch-only', metavar='VEHICLE_ID', action='append', default=[],
                   dest='switch_only',
                   help='switch only this vehicle from mqtt_direct to fwe (repeatable); '
                        'other eligible cars keep their current mode')
    whole = p.add_mutually_exclusive_group()
    whole.add_argument('--pause', action='store_true',
                       help='remove every vehicle and add none: each live interval closes '
                            'at --date; later runs are refused until --resume')
    whole.add_argument('--resume', action='store_true',
                       help='end a pause: add the tier back at --size, intervals from --date')
    args = p.parse_args(argv)
    if args.size > MAX_APPROVED_SIZE:
        p.error(f'--size {args.size} is not approved: the live tier stays at step 1 '
                f'({MAX_APPROVED_SIZE}); steps 50, 100 and 200 were descoped on 2026-10-22, '
                'and a larger tier is a new decision (docs/runbooks/live-tier-roster.md '
                '§ Stepping up)')
    if args.apply and not args.account_id:
        p.error('--apply requires --account-id')
    if args.pause and args.remove:
        p.error('--pause removes every vehicle; --remove does not apply to it')
    if args.pause or args.resume:
        try:
            datetime.date.fromisoformat(args.date)
        except ValueError:
            p.error(f'--date must be YYYY-MM-DD with --pause or --resume, got {args.date!r}')
    return args


# ── --apply: one vehicle's add / resume (review cycle 3 F1-F4, F8) ────────────
#
# A roster row moves absent -> 'provisioning' -> 'live'. Every write on the way is
# repeatable, so a run that dies at any step is finished by the next run:
#   * 'addedAt' is fixed by the first attempt; a resume opens / finds the interval
#     at that date, never at the re-run's --date (F2).
#   * mintedByRoster is evidence, not intent. A certificate that exists before the
#     roster's first attempt is never roster-minted (F1). The roster's certificate is
#     the one whose id the key-delivery writer returned to it, recorded on the row as
#     mintedCertificateId; only a certificate row with that id is retired. Timing is
#     no evidence: any writer can mint after a crashed attempt (review c4 C1). A crash
#     between the writer's return and that record leaves the certificate unproven, so
#     it is kept, untagged, and reported for the operator.
#   * The interval opens only after the row exists, and the row goes 'live' only
#     after the interval is open (F3), so a 'live' row always has its interval.


class _Refused(Exception):
    """The vehicle cannot join the tier this run (a provisioning refusal, no location)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _decimal(value):
    """A number as a DynamoDB-safe Decimal."""
    import decimal
    return decimal.Decimal(str(value))


def _now_naive_iso():
    """UTC now in the certificate row's createdAt format (naive isoformat)."""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None).isoformat()


def _cert_id(cert_tbl, vehicle_id):
    """None when the vehicle has no certificate row, else its certificateId ('' if absent)."""
    item = cert_tbl.get_item(Key={'vehicleId': vehicle_id}, ConsistentRead=True,
                             ProjectionExpression='vehicleId, certificateId').get('Item')
    if not isinstance(item, dict):
        return None
    return str(item.get('certificateId') or '')


def _roster_minted(row, cert_id):
    """Is the vehicle's current certificate the one the roster minted? Evidence only:
    the row's recorded mintedCertificateId equals the certificate row's id."""
    recorded = row.get('mintedCertificateId')
    return bool(row.get('mintedByRoster') is True and isinstance(recorded, str) and recorded
                and cert_id == recorded)


def _own_live_interval(rc, rec_tbl, vehicle_id, from_date):
    """The vehicle's own live interval opened at from_date, or None (coverageKey shape)."""
    key = f'live#{from_date}'
    for r in rc.read_intervals(rec_tbl, vehicle_id):
        if str(r.get(rc.SK, '')) == key:
            return r
    return None


def _add_vehicle(*, session, stage, add_date, plan_tbl, rec_tbl, cert_tbl, sm, rc,
                 v, fleet_id, mode, rank, prior, provision_for_operator, ProvisionError):
    """Bring one vehicle to 'live', resuming a row a crashed run left in 'provisioning'.

    Returns the row's final mintedByRoster. Raises _Refused when the vehicle cannot
    join (nothing of it is left behind); any other exception means "retry next run"
    (the 'provisioning' row stays and the next run resumes it).
    """
    vid = v['vehicleId']
    if not v.get('locationId'):
        raise _Refused('no locationId')     # F8: it could never be planned or closed out
    from_date = str((prior or {}).get('addedAt') or add_date)
    key = {'planDate': 'roster', 'sk': vid}
    row = {
        'planDate': 'roster', 'sk': vid, 'vehicleId': vid, 'vin': v['vin'],
        'fleetId': fleet_id, 'mode': mode, 'rank': rank, 'mintedByRoster': False,
        'addedAt': from_date,
        # DynamoDB refuses Python floats (boto3 TypeError): store a Decimal. Every
        # earlier test used MagicMock tables, which accept floats (review c3).
        'batteryCapacityKwh': _decimal(v.get('batteryCapacityKwh', 75.0)),
        'locationId': v.get('locationId', ''), 'fuelType': v.get('fuelType', ''),
        'state': 'provisioning',
    }
    minted = False
    if mode == 'mqtt_direct':
        cert_id = _cert_id(cert_tbl, vid)
        if cert_id is not None:
            if prior is None:
                plan_tbl.put_item(Item=row)   # a certificate that predates the roster (F1)
            else:
                minted = _roster_minted(prior, cert_id)
                if not minted and prior.get('mintAttemptAt'):
                    print(f'[!] {vid}: has a certificate the roster cannot prove it minted '
                          '(a run stopped mid-mint, or another writer minted it); kept and '
                          'not tagged. Retire it by hand if the roster minted it.')
        else:
            attempt = _now_naive_iso()
            if prior is None:
                # W11: the row exists before the mint, so a crash after it is tracked.
                plan_tbl.put_item(Item=dict(row, mintedByRoster=True, mintAttemptAt=attempt))
            else:
                plan_tbl.update_item(
                    Key=key,
                    UpdateExpression='SET mintedByRoster = :t, mintAttemptAt = :a '
                                     'REMOVE mintedCertificateId',
                    ExpressionAttributeValues={':t': True, ':a': attempt})
            try:
                res = provision_for_operator(session, stage=stage, vehicle_id=vid)
            except ProvisionError as exc:
                if exc.reason != 'already_has_certificate':
                    plan_tbl.delete_item(Key=key)   # nothing was minted (L4)
                    raise _Refused(exc.reason)
                # another writer minted it since our read: not the roster's certificate
            else:
                got = (res or {}).get('certificateId') if isinstance(res, dict) else None
                if not isinstance(got, str) or not got:
                    raise RuntimeError(f'{vid}: the key-delivery writer returned no certificateId')
                # The evidence for retiring it later (review c4 C1), before anything else.
                plan_tbl.update_item(
                    Key=key, UpdateExpression='SET mintedCertificateId = :c',
                    ExpressionAttributeValues={':c': got})
                minted = True
        if minted:
            # cms:tier=live only on a certificate the roster minted (R7); repeatable
            sm.tag_resource(SecretId=f'cms/{stage}/vehicle-cert/{vid}',
                            Tags=[{'Key': 'cms:tier', 'Value': 'live'}])
    elif prior is None:
        plan_tbl.put_item(Item=row)           # F3: 'provisioning' before the interval
    else:
        # A resumed fwe row keeps the roster's record of a certificate it minted (an
        # earlier mqtt_direct attempt): the final update writes mintedByRoster.
        minted = _roster_minted(prior, _cert_id(cert_tbl, vid))
    own = _own_live_interval(rc, rec_tbl, vid, from_date)
    if own is None:
        existing = rc.read_intervals(rec_tbl, vid)
        if check_interval_overlap(existing=existing,
                                  proposed={'source': 'live', 'fromDate': from_date}):
            raise rc.OverlapError(
                f'vehicle {vid} already has an open live interval starting '
                f'on or before {from_date}')
        rc.put_interval(rec_tbl, vehicle_id=vid, source='live', from_date=from_date,
                        writer=_WRITER, writer_version=_WRITER_VERSION)
    elif own.get('untilDate') is not None:
        raise RuntimeError(f'{vid}: its live interval from {from_date} is already closed')
    plan_tbl.update_item(
        Key=key, UpdateExpression='SET #st = :live, mintedByRoster = :m, #mo = :mode',
        ExpressionAttributeNames={'#st': 'state', '#mo': 'mode'},
        ExpressionAttributeValues={':live': 'live', ':m': minted, ':mode': mode})
    return minted


def _live_tier_mode():
    """The roster's one mode rule (spec § D8, decision 8): 'fwe' for every live-tier car
    while FWE drives are on; 'mqtt_direct' only while they are off (the pre-5.3 tier).
    The dry run, the add path and the in-place switch all use it."""
    from simulation.live_tier import planner as _planner  # noqa: PLC0415
    return 'fwe' if _planner.FWE_LIVE_DRIVES_ENABLED else 'mqtt_direct'


def run(argv=None):
    args = parse_args(argv)
    if args.apply:
        sts = boto3.client('sts', region_name=args.region)
        actual = sts.get_caller_identity()['Account']
        if actual != args.account_id:
            print(f'REFUSED: account {actual} != --account-id {args.account_id}',
                  file=sys.stderr)
            sys.exit(2)

    session  = boto3.Session(region_name=args.region)
    if not args.apply:
        _install_dry_run_guard(session, args.stage)
    ddb      = session.resource('dynamodb')
    plan_tbl = ddb.Table(f'cms-{args.stage}-storage-live-plan')

    pause = _load_pause(plan_tbl)
    if args.pause:
        _run_pause(args, session, ddb, plan_tbl, pause)   # exits
    if pause is not None and not args.resume:
        print(_pause_refusal(pause), file=sys.stderr)
        sys.exit(2)
    if args.resume:
        if pause is None:
            print('REFUSED: --resume, but the live tier is not paused', file=sys.stderr)
            sys.exit(2)
        pause_date = str(pause.get('pauseDate') or '')
        if args.date < pause_date:
            print(f'REFUSED: --date {args.date} is before the pause date {pause_date}',
                  file=sys.stderr)
            sys.exit(2)
        left = _roster_rows(plan_tbl)
        if left:
            print(f'REFUSED: the pause from {pause_date} is unfinished: {len(left)} roster '
                  f'row(s) remain ({", ".join(sorted(left))}). Finish it with '
                  f'--pause --apply --date {pause_date}.', file=sys.stderr)
            sys.exit(2)
        if args.apply:
            try:
                _clear_pause(plan_tbl, pause)
            except Exception as exc:
                print(f'REFUSED: the pause marker could not be cleared ({type(exc).__name__}: '
                      f'{exc}); nothing was added', file=sys.stderr)
                sys.exit(1)
            print(f'cleared the pause from {pause_date}; adding the tier back from {args.date}')
        else:
            print(f'dry run: --resume --apply would clear the pause from {pause_date} '
                  f'and add these vehicles from {args.date}')

    fleet_vehicles = discover(session, args.stage)
    # A2c: open do-not-drive recalls, read once for every vehicle's eligibility check. A
    # failed read is passed on as the exception, so every check fails: no vehicle is added,
    # and a live vehicle keeps its slot this run (A4).
    try:
        dnd_recalls = _open_dnd_recalls(session, args.stage)
    except Exception as exc:
        print(f'[!] do-not-drive recalls could not be read: {type(exc).__name__}: {exc}')
        dnd_recalls = exc
    # booked_share is only needed when rental participates in step 1
    shares: dict = {}
    if RENTAL_IN_STEP1:
        shares = booked_share(session, args.stage, fleet_vehicles=fleet_vehicles)
    has_shares = bool(shares)

    # Frozen ranking: load once; compute from shares on first --apply; dry runs never store
    ranking = _load_ranking(plan_tbl)
    if ranking is None:
        # Rental is ranked by booked share; when RENTAL_IN_STEP1=False it is
        # excluded unconditionally (user decision: rental is out of step 1).
        ranking = {
            fid: [v['vehicleId']
                  for v in rank_vehicles(vlist, n=len(vlist), booked_share=shares)]
            for fid, vlist in fleet_vehicles.items()
            if fid != 'demo-rental-carshare' or (RENTAL_IN_STEP1 and has_shares)
        }
        if args.apply and has_shares:
            _save_ranking(plan_tbl, ranking)

    alloc = SIZE_SPLIT[args.size]
    camp_tbl = ddb.Table(f'cms-{args.stage}-campaigns')

    # A3 always gets the campaigns table (Fix Group L1 "Roster", review c1 C5(a)). There
    # is no probe: an unreadable or missing table makes covers_vin answer None, A3 raises,
    # and A4 keeps existing cars and refuses new ones (fail closed). The earlier
    # describe_table probe skipped A3 on any failure, admitting unchecked cars.
    _camp_tbl_arg = camp_tbl

    if not args.apply:
        # W-R3-2: load existing roster so the dry run makes the same per-car
        # decisions as --apply (keep / switch-only / A3/A5 kept / A4 fail-safe).
        from boto3.dynamodb.conditions import Key as _K_dry
        _dry_existing: dict = {}
        _dry_prov_addedat: dict = {}  # W3: provisioning row → addedAt so dry-run uses same effective_from_date as --apply
        _kw_dry: dict = {'KeyConditionExpression': _K_dry('planDate').eq('roster')}
        while True:
            _resp_dry = plan_tbl.query(**_kw_dry)
            for _row in _resp_dry.get('Items', []):
                _sk = _row.get('sk', '')
                if _sk and not _sk.startswith('#'):
                    if _row.get('state') == 'provisioning':
                        _dry_prov_addedat[_sk] = _row.get('addedAt')
                    else:
                        _dry_existing[_sk] = _row
            if not _resp_dry.get('LastEvaluatedKey'):
                break
            _kw_dry['ExclusiveStartKey'] = _resp_dry['LastEvaluatedKey']

        _A3_A5_PREFIXES_DRY = (
            'no FWE certificate',
            'no running campaign covers ',
            'no snapshot odometer',
        )
        fwe_count = 0   # R3: cluster-wide across all fleets
        _dry_error = False
        _switch_only_dry_seen: set = set()   # S-R3-c: dry-run tracking
        _dry_rec_tbl = ddb.Table(f'cms-{args.stage}-storage-record-coverage')
        for fleet_id, n in alloc.items():
            if fleet_id == 'demo-rental-carshare' and not RENTAL_IN_STEP1:
                print(f'{fleet_id}: [!] out of step 1')
                continue
            vmap    = {v['vehicleId']: v for v in fleet_vehicles.get(fleet_id, [])}
            # The preview honours --remove, as --apply does (one run only).
            ordered = [vmap[vid] for vid in ranking.get(fleet_id, [])
                       if vid in vmap and vid not in set(args.remove)]
            # Two-pass walk: same structure as --apply (W-R3-3/W-R3-2).
            chosen: list = []
            modes: dict = {}

            # Pass 1: existing live cars hold their slots.
            for v in ordered:
                if len(chosen) >= n:
                    break
                vid = v['vehicleId']
                if vid not in _dry_existing:
                    continue
                entry = _dry_existing[vid]
                try:
                    reason = _check_eligibility(session, args.stage, v,
                                                dnd_recalls=dnd_recalls,
                                                campaigns_table=_camp_tbl_arg)
                except Exception as exc:
                    # A4: report the error; the car is kept (exit 1) but mode is
                    # unknown, so don't print mode= (same as what --apply shows).
                    print(f'[!] {vid}: eligibility check failed: '
                          f'{type(exc).__name__}: {exc}')
                    _dry_error = True
                    continue
                if reason:
                    if any(reason.startswith(_p) for _p in _A3_A5_PREFIXES_DRY):
                        print(f'[!] {vid}: {reason}; kept')
                        _cur_mode = entry.get('mode', 'mqtt_direct')
                        modes[vid] = _cur_mode
                        chosen.append(v)
                        _dry_error = True
                    else:
                        print(f'[!] {vid} skipped: {reason}')
                    continue
                # Mode after the run: fwe if the car would switch, else current mode.
                _cur_mode = entry.get('mode', 'mqtt_direct')
                from simulation.live_tier import planner as _planner  # noqa: PLC0415
                # S-R3-c: track which --switch-only ids match an existing mqtt_direct car.
                if args.switch_only and vid in args.switch_only and _cur_mode == 'mqtt_direct':
                    _switch_only_dry_seen.add(vid)
                if _cur_mode == 'mqtt_direct' and _live_tier_mode() == 'fwe' and (
                        not args.switch_only or vid in args.switch_only):
                    modes[vid] = 'fwe'
                else:
                    modes[vid] = _cur_mode
                chosen.append(v)

            # Pass 2: new cars fill remaining slots.
            for v in ordered:
                if len(chosen) >= n:
                    break
                vid = v['vehicleId']
                if vid in _dry_existing:
                    continue
                try:
                    reason = _check_eligibility(session, args.stage, v,
                                                dnd_recalls=dnd_recalls,
                                                campaigns_table=_camp_tbl_arg)
                except Exception as exc:
                    print(f'[!] {vid}: eligibility check failed: '
                          f'{type(exc).__name__}: {exc}')
                    _dry_error = True
                    continue
                if reason:
                    print(f'[!] {vid} skipped: {reason}')
                    continue
                # D9: skip a car with an agent interval covering the add date (W1).
                # W3: for a resumed provisioning car use its addedAt (same logic as --apply).
                _dry_effective_from = str(_dry_prov_addedat.get(vid) or args.date)
                try:
                    _agent_skip = _check_agent_interval(_dry_rec_tbl, vid,
                                                        from_date=_dry_effective_from)
                except Exception as _ae:
                    print(f'[!] {vid}: agent interval check failed: '
                          f'{type(_ae).__name__}: {_ae}')
                    _dry_error = True
                    continue
                if _agent_skip:
                    print(f'[!] {vid} skipped: {_agent_skip}')
                    continue
                modes[vid] = _live_tier_mode()
                chosen.append(v)

            note = ('  [!] rental not ranked (no bookings)'
                    if (not has_shares and fleet_id == 'demo-rental-carshare')
                    else '')
            is_unranked = not has_shares and fleet_id == 'demo-rental-carshare'
            short = len(chosen) < n and not is_unranked
            print(f'{fleet_id}: {len(chosen)}/{n}{note}{"  [!] short" if short else ""}')
            for v in chosen:
                print(f'  {v["vehicleId"]} mode={modes[v["vehicleId"]]}')
            fwe_ids = [vid for vid, m in modes.items() if m == 'fwe']
            if fwe_ids:
                print(f'  FWE: {" ".join(fwe_ids)}')
            if short:
                sys.exit(1)
        # S-R3-c: dry-run reports unmatched --switch-only ids and exits 1.
        if args.switch_only:
            _unmatched_dry = sorted(set(args.switch_only) - _switch_only_dry_seen)
            if _unmatched_dry:
                for _u in _unmatched_dry:
                    print(f'[!] {_u}: not an existing mqtt_direct live car (--switch-only)')
                _dry_error = True
        if _dry_error:
            sys.exit(1)
        sys.exit(0)

    # ── --apply path ──────────────────────────────────────────────────────────
    from vehicle_cert_provision import ProvisionError, provision_for_operator  # noqa
    from _lib import record_coverage as _rc                                     # noqa

    rec_tbl = ddb.Table(f'cms-{args.stage}-storage-record-coverage')
    sm      = session.client('secretsmanager')
    remove_ids = set(args.remove)

    _had_error = False  # set by this run's add/removal failures (not refusals); exit 1 at end
    # A2c: an unreadable recall source fails the run. Live vehicles keep their slot (A4) and
    # none is added, but a recalled live vehicle stays live, so the exit code must say so.
    if isinstance(dnd_recalls, Exception):
        _had_error = True

    # Load current roster (planDate='roster', non-# sk rows)
    from boto3.dynamodb.conditions import Key as _K
    existing_roster: dict = {}
    prior_provisioning: dict = {}   # rows a crashed earlier run left in 'provisioning'
    kw_r: dict = {'KeyConditionExpression': _K('planDate').eq('roster')}
    while True:
        resp_r = plan_tbl.query(**kw_r)
        for row in resp_r.get('Items', []):
            sk = row.get('sk', '')
            # L4: a 'provisioning' row means the prior run crashed between the
            # provisional put and the provision call; treat it as not-yet-added
            # so the add path runs again (not skipped via existing_roster).
            if sk and not sk.startswith('#') and row.get('state') != 'provisioning':
                existing_roster[sk] = row
            elif sk and not sk.startswith('#'):
                prior_provisioning[sk] = row
        if not resp_r.get('LastEvaluatedKey'):
            break
        kw_r['ExclusiveStartKey'] = resp_r['LastEvaluatedKey']

    cert_tbl = ddb.Table(f'cms-{args.stage}-storage-vehicle-certificates')
    # R3: the FWE cap is cluster-wide; live FWE rows already hold their slots.
    fwe_count = sum(1 for r in existing_roster.values() if r.get('mode') == 'fwe')
    _switch_only_seen: set = set()   # S-R3-c: ids in --switch-only matched as mqtt_direct live
    for fleet_id, n in alloc.items():
        if fleet_id == 'demo-rental-carshare' and not RENTAL_IN_STEP1:
            print(f'{fleet_id}: [!] out of step 1')
            continue
        if fleet_id not in ranking:
            # Unranked (rental without bookings): touch nothing, not even removals,
            # so an Athena outage at a later step cannot empty the rental live set.
            print(f'{fleet_id}: [!] not ranked (no bookings); not applied, nothing removed')
            continue
        vmap    = {v['vehicleId']: v for v in fleet_vehicles.get(fleet_id, [])}
        ordered = [vmap[vid] for vid in ranking.get(fleet_id, [])
                   if vid in vmap and vid not in remove_ids]
        # W-R3-3: two-pass walk — existing live cars hold their slots before any new car
        # is admitted; new cars fill only the slots left, in rank order.  If existing
        # eligible cars exceed the fleet's size, the lowest-ranked ones overflow as today.
        _rank_of = {v['vehicleId']: rank for rank, v in enumerate(ordered, 1)}
        _A3_A5_PREFIXES = (
            'no FWE certificate',
            'no running campaign covers ',
            'no snapshot odometer',
        )
        kept: list = []
        added = minted_n = refused = 0

        # Pass 1: existing live cars hold their slots before new cars are admitted.
        for v in ordered:
            if len(kept) >= n:
                break
            vid = v['vehicleId']
            if vid not in existing_roster:
                continue
            entry = existing_roster[vid]
            # A removal that stopped after closing the interval (review c4 W1): the
            # vehicle is on its way out whatever this run's --remove says. Not kept,
            # so the removal loop below finishes it and the next vehicle takes the slot.
            own = _own_live_interval(_rc, rec_tbl, vid, str(entry.get('addedAt') or ''))
            if own is not None and own.get('untilDate') is not None:
                print(f'[!] {vid}: its live interval closed on {own.get("untilDate")} '
                      '(a removal stopped part-way); finishing the removal')
                continue
            # A3: existing live vehicle — check it is still eligible.
            # fwe_count was pre-seeded from existing roster at startup.
            try:
                reason = _check_eligibility(session, args.stage, v, dnd_recalls=dnd_recalls,
                                            campaigns_table=_camp_tbl_arg)
            except Exception as exc:
                # A4: read failure → keep slot this run (fail-safe); exit 1
                # like the do-not-drive-recall read failure (S-R3-d).
                print(f'[!] {vid}: eligibility check failed: '
                      f'{type(exc).__name__}: {exc}')
                kept.append(vid)
                _had_error = True
                continue
            if reason:
                # A3/A5: soft refusal — keep at current mode, report, exit 1.
                # A1/A2 hard refusals: removal loop handles it (same as before).
                if any(reason.startswith(_p) for _p in _A3_A5_PREFIXES):
                    print(f'[!] {vid}: {reason}; kept')
                    kept.append(vid)
                    _had_error = True
                else:
                    print(f'[!] {vid} skipped: {reason}')
                continue  # removal loop finishes non-kept cars
            # Task 5.3 stage 3: switch mode mqtt_direct → fwe in place when eligible.
            # A conditional update writes ONLY the mode field; the live interval is
            # not touched (build-facts.md Fact 5).
            # Condition: state=live AND mode=mqtt_direct (another run may have switched).
            # Require _camp_tbl_arg is not None: campaign coverage must be verified
            # before switching (spec: "certificate present, a campaign covers it").
            _cur_mode = entry.get('mode', 'mqtt_direct')
            from simulation.live_tier import planner as _planner  # noqa: PLC0415
            # S-R3-c: track which --switch-only ids match an existing mqtt_direct live car.
            if args.switch_only and vid in args.switch_only and _cur_mode == 'mqtt_direct':
                _switch_only_seen.add(vid)
            # Every eligible car switches, roster-minted certificates included: that
            # is all 18 live cars, whose certificates the roster minted, so
            # discover()'s fweProvisioned is False for each of them (build-facts
            # Fact 4). _check_eligibility has just passed A3/A5 for this car (a
            # certificate row, a RUNNING campaign covering it, a snapshot odometer),
            # so nothing more is read here. mintedByRoster is not touched.
            if _cur_mode == 'mqtt_direct' and _live_tier_mode() == 'fwe' and (
                    not args.switch_only or vid in args.switch_only):
                from boto3.dynamodb.conditions import Attr as _Attr  # noqa: PLC0415
                try:
                    plan_tbl.update_item(
                        Key={'planDate': 'roster', 'sk': vid},
                        UpdateExpression='SET #mo = :fwe',
                        ConditionExpression=(
                            _Attr('state').eq('live')
                            & _Attr('mode').eq('mqtt_direct')
                        ),
                        ExpressionAttributeNames={'#mo': 'mode'},
                        ExpressionAttributeValues={':fwe': 'fwe'},
                    )
                    print(f'  {vid}: mode mqtt_direct → fwe (in place)')
                    fwe_count += 1
                except plan_tbl.meta.client.exceptions.ConditionalCheckFailedException:
                    pass  # already switched or no longer live; skip silently
                except Exception as exc:  # noqa: BLE001
                    print(f'[!] {vid}: mode switch failed: {type(exc).__name__}: {exc}')
            kept.append(vid)

        # Pass 2: new (and resumed 'provisioning') cars fill remaining slots in rank order.
        for v in ordered:
            if len(kept) >= n:
                break
            vid = v['vehicleId']
            if vid in existing_roster:
                continue  # processed in pass 1
            rank = _rank_of[vid]
            prior = prior_provisioning.get(vid)
            if prior is not None:
                # A removal that stopped after closing the interval: skip as in pass 1.
                own = _own_live_interval(_rc, rec_tbl, vid, str(prior.get('addedAt') or ''))
                if own is not None and own.get('untilDate') is not None:
                    print(f'[!] {vid}: its live interval closed on {own.get("untilDate")} '
                          '(a removal stopped part-way); finishing the removal')
                    continue
            # Task 5.3: the same rule as the dry run and the in-place switch, for new and
            # resumed rows alike (a 'provisioning' row a crashed run left in mqtt_direct
            # resumes as fwe). A3 below refuses a car with no certificate row.
            mode = _live_tier_mode()
            # A1/A2/A3: eligibility check before attempting to add a new (or resumed) vehicle.
            try:
                reason = _check_eligibility(
                    session, args.stage, v,
                    dnd_recalls=dnd_recalls,
                    campaigns_table=_camp_tbl_arg,
                )
            except Exception as exc:
                # A4: add not attempted, exits 1 at end (_had_error path).
                # A resumed provisioning vehicle keeps its slot so the next run
                # retries it instead of minting a replacement (W1 invariant).
                print(f'[!] {vid}: eligibility check failed: '
                      f'{type(exc).__name__}: {exc}')
                _had_error = True
                if prior is not None:
                    kept.append(vid)
                    if mode == 'fwe':
                        fwe_count += 1
                continue
            if reason:
                print(f'[!] {vid} skipped: {reason}')
                continue
            # D9: skip a car with an agent interval covering the add date (W1).
            # Pass the effective from_date: for a resumed provisioning car it is
            # the earlier addedAt; for a new car it is args.date.
            effective_from_date = str((prior or {}).get('addedAt') or args.date)
            try:
                _agent_skip_apply = _check_agent_interval(rec_tbl, vid,
                                                          from_date=effective_from_date)
            except Exception as _ae:
                print(f'[!] {vid}: agent interval check failed: '
                      f'{type(_ae).__name__}: {_ae}')
                _had_error = True
                # S4: a resumed provisioning car keeps its slot so the next run
                # retries it; same invariant as eligibility failures (A4).
                if prior is not None:
                    kept.append(vid)
                    if mode == 'fwe':
                        fwe_count += 1
                continue
            if _agent_skip_apply:
                print(f'[!] {vid} skipped: {_agent_skip_apply}')
                continue
            try:
                m = _add_vehicle(
                    session=session, stage=args.stage, add_date=args.date,
                    plan_tbl=plan_tbl, rec_tbl=rec_tbl, cert_tbl=cert_tbl, sm=sm, rc=_rc,
                    v=v, fleet_id=fleet_id, mode=mode, rank=rank, prior=prior,
                    provision_for_operator=provision_for_operator,
                    ProvisionError=ProvisionError)
            except _Refused as exc:
                print(f'[!] {vid} refused: {exc.reason}')
                refused += 1
                continue
            except Exception as exc:   # retried by the next run (row stays 'provisioning')
                print(f'[!] {vid}: {type(exc).__name__}: {exc}')
                _had_error = True
                kept.append(vid)
                if mode == 'fwe':
                    fwe_count += 1
                continue
            kept.append(vid)
            added += 1
            minted_n += int(bool(m))
            if mode == 'fwe':
                fwe_count += 1

        # Removals: live rows no longer kept (explicit --remove or overflow), and
        # 'provisioning' rows a crashed run left that no longer hold a slot (F4).
        keep = set(kept)
        removed = 0
        leaving = [(vid, e) for vid, e in existing_roster.items()]
        leaving += [(vid, e) for vid, e in prior_provisioning.items()]
        for vid, entry in leaving:
            if entry.get('fleetId') != fleet_id or vid in keep:
                continue
            try:
                _execute_removal(session, args.stage, vid, entry, args.date,
                                 plan_tbl, ddb)
                removed += 1
            except Exception as exc:
                # N1: report, continue remaining vehicles/fleets, exit non-zero at end
                print(f'[!] {vid}: {type(exc).__name__}: {exc}')
                _had_error = True
        short = len(kept) < n
        print(f'{fleet_id}: {len(kept)}/{n} (added {added}, minted {minted_n}, '
              f'removed {removed}, refused {refused}){"  [!] short" if short else ""}')
        # A short fleet is reported, not failed: the dry run is the size gate (it exits 1
        # when short); --apply's exit code means "something failed this run".

    # S-R3-c: --switch-only ids that don't match any existing mqtt_direct live car exit 1.
    if args.switch_only:
        _unmatched = sorted(set(args.switch_only) - _switch_only_seen)
        if _unmatched:
            for _u in _unmatched:
                print(f'[!] {_u}: not an existing mqtt_direct live car (--switch-only)')
            _had_error = True
    if _had_error:
        sys.exit(1)


def _execute_removal(session, stage, vehicle_id, roster_entry, removal_date,
                     plan_tbl, ddb):
    """Take one vehicle out of the tier; every step is repeatable (N1, F5).

    Order: interval close, closing depot session, certificate retirement (only a
    certificate the roster minted), roster row delete. The vehicle's own live
    interval (coverageKey live#<addedAt>) decides what is left to do:
      * open   -> close it at removal_date;
      * closed -> an earlier run closed it; keep its untilDate (F5);
      * absent -> the row never went live (a stranded 'provisioning' row, F4).
    The closing session is for the day before the interval's untilDate, so every
    attempt writes the same session (write_session is idempotent on its id).
    When the planner put that day's depot session after the evening peak, on
    untilDate itself (unpriced by ADP), the closing session carries its charge.
    The certificate is retired only on evidence (_roster_minted: the row's recorded
    mintedCertificateId is the certificate row's id), for 'live' and 'provisioning'
    rows alike, so a certificate that predates the roster, or that another writer
    minted after a crash or after the vehicle went live, is never retired.
    """
    from _lib import record_coverage as _rc
    from simulation.live_tier.charging_session_writer import build_session, write_session
    from simulation.live_tier import planner as _planner
    from simulation.live_tier.plan_store import query_items as _query_items
    rec_tbl  = ddb.Table(f'cms-{stage}-storage-record-coverage')
    ch_tbl   = ddb.Table(f'cms-{stage}-storage-charging-sessions')
    cert_tbl = ddb.Table(f'cms-{stage}-storage-vehicle-certificates')
    cert_id  = _cert_id(cert_tbl, vehicle_id)
    if _planner.FWE_LIVE_DRIVES_ENABLED and cert_id is not None:
        # FWE-only tier: never retire the certificate; the FleetWise-only tier cannot
        # mint a replacement (§ D8 "roster-minted certificates stay").
        minted = False
        print(f'  {vehicle_id}: FWE drives on; certificate kept')
    else:
        minted   = _roster_minted(roster_entry, cert_id)
        if cert_id is not None and not minted and roster_entry.get('mintAttemptAt'):
            print(f'[!] {vehicle_id}: certificate kept (the roster cannot prove it minted it)')
    vehicle = {'vehicleId': vehicle_id,
               'vin':       roster_entry.get('vin', ''),
               'fleetId':   roster_entry.get('fleetId', '')}
    actions = build_removal_actions(vehicle, removal_date=removal_date,
                                    minted_by_roster=minted)
    from_d  = str(roster_entry.get('addedAt', removal_date))
    own     = _own_live_interval(_rc, rec_tbl, vehicle_id, from_d)
    is_open = own is not None and own.get('untilDate') is None
    until   = None if own is None else own.get('untilDate')
    cap     = float(roster_entry.get('batteryCapacityKwh') or 75.0)
    iot     = session.client('iot')
    sm      = session.client('secretsmanager')

    for act in actions:
        kind = act['kind']
        if kind == 'interval_close':
            if is_open:
                _rc.close_interval(rec_tbl, vehicle_id=vehicle_id, source='live',
                                   from_date=from_d, until_date=removal_date,
                                   writer=_WRITER, writer_version=_WRITER_VERSION)
                until = removal_date
        elif kind == 'closing_depot_session':
            if until is None:
                continue            # never live: nothing to close out
            # S-N2: only EVs need a closing charge session
            if not _planner._is_ev({'fuelType': roster_entry.get('fuelType', '')}):
                continue
            # R6: session on the last live day (untilDate - 1), 22:00-23:59Z
            last_live = (
                datetime.date.fromisoformat(str(until))
                - datetime.timedelta(days=1)
            ).isoformat()
            # SoC: the planned end-of-day SoC on last_live (or the day before): the
            # depot session's socAfterPct, else the last drive's chargeAfter.socAfterPct,
            # else its startSocPct. No planned SoC (e.g. an FWE vehicle while its drives
            # are off) means nothing is known to charge: no session (review c3 W-A1).
            soc_before = None
            soc_floor = None
            plan_items_tbl = ddb.Table(f'cms-{stage}-storage-live-plan')
            prev2 = (
                datetime.date.fromisoformat(last_live)
                - datetime.timedelta(days=1)
            ).isoformat()
            for check_date in (last_live, prev2):
                items = _query_items(plan_items_tbl, check_date)
                v_items = [i for i in items if i.get('vehicleId') == vehicle_id
                           and i.get('kind') in ('drive', 'depot_session')]
                if v_items:
                    depot_items = [i for i in v_items if i.get('kind') == 'depot_session']
                    if depot_items:
                        latest = max(depot_items, key=lambda i: i.get('sk', ''))
                        raw = latest.get('socAfterPct')
                        # A depot session the planner started after the evening peak, on
                        # untilDate, is priced on that UTC day, outside this interval, and
                        # battery_boundary_report rule 2 finds no session on the last live day.
                        # The closing session carries that night's charge instead, from the
                        # session's start SoC (issue 2026-11-02-depot-charging-at-peak, user's
                        # answer (a); a car live again from untilDate gets both priced, see its
                        # report). A session planned for the day before starts before untilDate.
                        if (str(latest.get('startAt', ''))[:10] >= str(until)
                                and raw is not None
                                and latest.get('socBeforePct') is not None):
                            soc_floor = float(raw)
                            raw = latest.get('socBeforePct')
                    else:
                        latest = max(v_items, key=lambda i: i.get('sk', ''))
                        charge_after = latest.get('chargeAfter') or {}
                        raw = charge_after.get('socAfterPct') or latest.get('startSocPct')
                    if raw is not None:
                        soc_before = float(raw)
                    break
            if soc_before is None:
                print(f'  {vehicle_id}: no planned SoC for {last_live}; no closing session')
                continue
            target_soc = _planner.day_start_soc(vehicle_id, from_d)
            # Up to the addedAt draw; after an after-peak session, at least to that
            # session's end SoC (what the old start rule priced on the last live day).
            soc_after = target_soc if soc_floor is None else max(target_soc, soc_floor)
            # L5: skip when already at or above it — nothing to charge
            if soc_before >= soc_after:
                continue
            # lat/lon from fleet-locations; never write 0,0. A missing location skips
            # the session only, so the interval still closes and the cert retires (F8).
            fleet_id    = roster_entry.get('fleetId', '')
            location_id = roster_entry.get('locationId', '')
            loc_item = None
            if location_id:
                locs_tbl = ddb.Table(f'cms-{stage}-storage-fleet-locations')
                loc_item = locs_tbl.get_item(
                    Key={'fleetId': fleet_id, 'locationId': location_id}).get('Item')
            if not loc_item:
                print(f'[!] {vehicle_id}: no fleet-locations row for '
                      f'{fleet_id!r}/{location_id!r}; no closing session')
                continue
            latitude  = float(loc_item['latitude'])
            longitude = float(loc_item['longitude'])
            kwh = (soc_after - soc_before) / 100.0 * cap
            write_session(ch_tbl, build_session(
                vehicle_id=vehicle_id, vin=roster_entry.get('vin', vehicle_id),
                fleet_id=fleet_id,
                start_at=f'{last_live}T22:00:00Z',
                end_at=f'{last_live}T23:59:00Z',
                kwh=kwh, rate_kw=_planner.DEPOT_CHARGE_KW,
                soc_before=soc_before, soc_after=soc_after, battery_kwh=cap,
                station_type='depot', power_class='l2',
                latitude=latitude, longitude=longitude,
                plan_item_id=f'closing-{vehicle_id}-{last_live}',
            ))
        elif kind == 'retire_certificate':
            import vehicle_iot_teardown as _iot_td
            # force-deletes the secret so re-minting the same vehicleId works
            # immediately; RecoveryWindowInDays=7 would block the name until expiry
            _iot_td.remove_vehicle_credentials(
                iot, sm, cert_tbl,
                stage=stage,
                vehicle_id=vehicle_id,
                vin=roster_entry.get('vin') or None,
            )
        elif kind == 'schedule_secret_deletion':
            pass  # handled above by remove_vehicle_credentials (force-delete)
        elif kind == 'roster_entry_delete':
            plan_tbl.delete_item(Key={'planDate': 'roster', 'sk': vehicle_id})


main = run


if __name__ == '__main__':
    main()
