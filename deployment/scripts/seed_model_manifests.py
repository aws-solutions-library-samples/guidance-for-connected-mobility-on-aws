"""
Seed cms-{STAGE}-model-manifest with the seven Meridian model manifests as DRAFT rows.
Run with --activate once their decoder manifests are published to promote DRAFT rows to ACTIVE.

Default run: each manifest is written with
  put_item(..., ConditionExpression="attribute_not_exists(pk)")
and status=DRAFT. If the row already exists (ConditionalCheckFailedException), only powertrain is
backfilled if the row lacks it; status, decoderManifestRef, and modelManifestVersion are never
changed (D10 — a seed never lowers a model's status).

--activate: calls check_activation (model_check.py) for every seed row first; if any check fails,
prints all refusals and exits 2 with zero writes. For rows whose status is DRAFT, promotes to ACTIVE
with an atomic update_item that guards on status=DRAFT and decoderManifestRef matching the seed's
value. ACTIVE rows are skipped. Rows not in this seed are never touched.

T2.2a (retire spec D2, D10): the retired baseline model is not seeded here — it is retired via
retire_model.py --phase4-retire-model (data migration, D11 P4).

Uses the decoder-manifest schema convention:
  pk = MODEL#{name}#{version}
  sk = MODEL#{name}

T5.3 (D9): each Meridian manifest carries `didProfileRef`, a reference to a DID profile in
powertrain_profiles.py (e.g. 'meridian-ev-v1'). The reference is a name string, not an inline
blob, so profiles are shared where OEMs share an ECU platform and can be revised without rewriting
every manifest.

didProfileRef values (from powertrain_profiles module constants):
  Windrose / Trailwind / Crestwind / Zephyr  → DID_PROFILE_EV  ('meridian-ev-v1')
  Azimuth                                    → DID_PROFILE_HYBRID
  Mistral                                    → DID_PROFILE_ICE_GASOLINE
  Sirocco                                    → DID_PROFILE_ICE_DIESEL
"""

import argparse
import os
import sys as _sys

# Resolve AWS account ID at runtime — never hardcode in source.
import boto3
_ACCOUNT_ID = os.environ.get("AWS_ACCOUNT_ID") or boto3.client("sts").get_caller_identity()["Account"]

from botocore.exceptions import ClientError
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Import DID profile reference constants from powertrain_profiles.
# These are name strings (e.g. 'meridian-ev-v1'), not inline data.
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)
# signal_attribution (derive_counts, D21/F9) lives in services/simulation.
_SIM_DIR = os.path.abspath(os.path.join(_SCRIPTS_DIR, '..', '..', 'services', 'simulation'))
if _SIM_DIR not in _sys.path:
    _sys.path.insert(0, _SIM_DIR)

from powertrain_profiles import (  # noqa: E402
    DID_PROFILE_EV,
    DID_PROFILE_HYBRID,
    DID_PROFILE_ICE_GASOLINE,
    DID_PROFILE_ICE_DIESEL,
)

REGION = os.environ.get('AWS_REGION') or 'us-east-1'
PROFILE = os.environ.get('AWS_PROFILE', 'default')
STAGE = os.environ.get('DEPLOYMENT_STAGE', 'prod')

session = boto3.Session(profile_name=PROFILE, region_name=REGION)
dynamodb = session.resource('dynamodb')
table = dynamodb.Table(f'cms-{STAGE}-model-manifest')

NOW = datetime.now(timezone.utc).isoformat()

# ---------------------------------------------------------------------------
# Powertrain-correct ECU sets for Meridian model manifests — T5.2 (D23).
#
# Four ECU lists derived from D23's powertrain table.
# signalCount is intentionally absent — derive_counts() supplies it (D21/F9).
# Do NOT hand-write signalCount.
#
# Per D23:
#   EV       — no ECM (no engine, no EVAP); HV pack present (BMS+CCU)
#   HYBRID   — ECM present (combustion engine + EVAP); HV pack present (BMS+CCU)
#   GASOLINE — ECM present (engine + EVAP system); no HV pack (no CCU)
#              BMS present for 12V starter battery (ECU_BATTERY_12V)
#   DIESEL   — ECM present (engine only; no EVAP — gasoline-only system per F11/DX30)
#              BMS present for 12V starter battery (ECU_BATTERY_12V)
#              no CCU
# ---------------------------------------------------------------------------
_MERIDIAN_ECU_EV = [
    {'ecu': 'TCU',  'displayName': 'Telematics Control Unit',   'baselineVersion': '4.2.0'},
    {'ecu': 'BMS',  'displayName': 'Battery Management System', 'baselineVersion': '3.1.0'},
    {'ecu': 'VCU',  'displayName': 'Vehicle Control Unit',      'baselineVersion': '7.1.0'},
    {'ecu': 'BCM',  'displayName': 'Body Control Module',       'baselineVersion': '2.6.0'},
    {'ecu': 'ADAS', 'displayName': 'ADAS Domain Controller',    'baselineVersion': '2.1.0'},
    {'ecu': 'IVI',  'displayName': 'Infotainment & Cluster',    'baselineVersion': '14.1.0'},
    {'ecu': 'GW',   'displayName': 'Central Gateway',           'baselineVersion': '1.6.0'},
    {'ecu': 'CCU',  'displayName': 'Charger Control Unit',      'baselineVersion': '2.1.0'},
    # No ECM — full-EV vehicles have no engine controller.
]

_MERIDIAN_ECU_HYBRID = [
    {'ecu': 'TCU',  'displayName': 'Telematics Control Unit',   'baselineVersion': '4.2.0'},
    {'ecu': 'BMS',  'displayName': 'Battery Management System', 'baselineVersion': '3.0.5'},
    {'ecu': 'VCU',  'displayName': 'Vehicle Control Unit',      'baselineVersion': '7.0.5'},
    {'ecu': 'BCM',  'displayName': 'Body Control Module',       'baselineVersion': '2.5.0'},
    {'ecu': 'ADAS', 'displayName': 'ADAS Domain Controller',    'baselineVersion': '2.0.0'},
    {'ecu': 'IVI',  'displayName': 'Infotainment & Cluster',    'baselineVersion': '14.0.0'},
    {'ecu': 'GW',   'displayName': 'Central Gateway',           'baselineVersion': '1.5.0'},
    {'ecu': 'CCU',  'displayName': 'Charger Control Unit',      'baselineVersion': '2.0.0'},
    {'ecu': 'ECM',  'displayName': 'Engine Control Module',     'baselineVersion': '5.2.0'},
    # ECM present: hybrid has a combustion engine (ECU_ENGINE + ECU_EVAP).
    # BMS+CCU present: hybrid has a high-voltage pack and charger system.
]

_MERIDIAN_ECU_ICE_GASOLINE = [
    {'ecu': 'TCU',  'displayName': 'Telematics Control Unit',   'baselineVersion': '4.1.0'},
    {'ecu': 'BMS',  'displayName': 'Battery Management System', 'baselineVersion': '2.0.0'},
    {'ecu': 'VCU',  'displayName': 'Vehicle Control Unit',      'baselineVersion': '6.5.0'},
    {'ecu': 'BCM',  'displayName': 'Body Control Module',       'baselineVersion': '2.5.0'},
    {'ecu': 'ADAS', 'displayName': 'ADAS Domain Controller',    'baselineVersion': '1.8.0'},
    {'ecu': 'IVI',  'displayName': 'Infotainment & Cluster',    'baselineVersion': '13.5.0'},
    {'ecu': 'GW',   'displayName': 'Central Gateway',           'baselineVersion': '1.5.0'},
    {'ecu': 'ECM',  'displayName': 'Engine Control Module',     'baselineVersion': '5.0.0'},
    # ECM present: gasoline engine with EVAP system (ECU_ENGINE + ECU_EVAP).
    # BMS present for 12V starter battery only (ECU_BATTERY_12V, not HV pack).
    # No CCU: no charger control unit on a pure ICE vehicle.
]

_MERIDIAN_ECU_ICE_DIESEL = [
    {'ecu': 'TCU',  'displayName': 'Telematics Control Unit',   'baselineVersion': '4.1.0'},
    {'ecu': 'BMS',  'displayName': 'Battery Management System', 'baselineVersion': '2.0.0'},
    {'ecu': 'VCU',  'displayName': 'Vehicle Control Unit',      'baselineVersion': '6.5.0'},
    {'ecu': 'BCM',  'displayName': 'Body Control Module',       'baselineVersion': '2.5.0'},
    {'ecu': 'ADAS', 'displayName': 'ADAS Domain Controller',    'baselineVersion': '1.8.0'},
    {'ecu': 'IVI',  'displayName': 'Infotainment & Cluster',    'baselineVersion': '13.5.0'},
    {'ecu': 'GW',   'displayName': 'Central Gateway',           'baselineVersion': '1.5.0'},
    {'ecu': 'ECM',  'displayName': 'Engine Control Module',     'baselineVersion': '5.1.0'},
    # ECM present: diesel engine (ECU_ENGINE only).
    # ECU_EVAP is absent at the PROFILE layer — EVAP is gasoline-only (D23/F11/DX30).
    # BMS present for 12V starter battery only (ECU_BATTERY_12V, not HV pack).
    # No CCU: no charger control unit on a pure ICE vehicle.
]

# ---------------------------------------------------------------------------
# MODEL_MANIFESTS — the seven Meridian lines seeded as DRAFT (T2.2a D2).
#
# The retired baseline model is intentionally absent: it is retired via retire_model.py
# --phase4-retire-model, not by this seed (spec retire-cms-fleet-model D11 P4).
#
# No item carries isDefault — no model is a platform default (D2).
#
# powertrain: 'EV' | 'HYBRID' | 'ICE_DIESEL' | 'ICE_GASOLINE'
# These labels are pinned by the red-phase tests (test_ecu_powertrain_profiles.py
# PROFILE_* and test_vehicle_brand_conversion.py VALID_PROFILES). Do NOT re-case.
#
# decoderManifestRef: matches deployment/config/fwe_model_manifests.yaml (T2.2a M13).
# signalCount: absent; build_item() derives it from derive_counts() over the live signal catalog at seed
# time (D21/F9; user decision 2026-12-12, issue 2026-12-10-knickknacks-cms-batch decisions item 2).
# ---------------------------------------------------------------------------
MODEL_MANIFESTS = [
    {
        'modelManifestName':    'MERIDIAN-WINDROSE',
        'modelManifestVersion': '1',
        'displayName':          'Meridian Windrose',
        'modelLine':            'Windrose',
        'vehicleType':          'SUV',
        'powertrain':           'EV',
        'modelYears':           [2022, 2024, 2026],
        'platform':             'Meridian',
        'productionPhase':      'production',
        'description':          'Meridian Windrose — full-EV SUV (D22). No ECM — battery-electric; ECU_ENGINE and ECU_EVAP absent per D23.',
        'decoderManifestRef':   'meridian-windrose-v1',
        'ecuConfigId':          'ECU-CONFIG-MERIDIAN-EV',
        'didProfileRef':        DID_PROFILE_EV,
        'ecus':                 list(_MERIDIAN_ECU_EV),
        'vehicleCount':         0,
        'fleetIds':             [],
    },
    {
        'modelManifestName':    'MERIDIAN-TRAILWIND',
        'modelManifestVersion': '1',
        'displayName':          'Meridian Trailwind',
        'modelLine':            'Trailwind',
        'vehicleType':          'SUV',
        'powertrain':           'EV',
        'modelYears':           [2023, 2025],
        'platform':             'Meridian',
        'productionPhase':      'production',
        'description':          'Meridian Trailwind — full-EV SUV (D22). 2023 is the CES demo vehicle. No ECM — battery-electric; ECU_ENGINE and ECU_EVAP absent per D23.',
        'decoderManifestRef':   'meridian-trailwind-v1',
        'ecuConfigId':          'ECU-CONFIG-MERIDIAN-EV',
        'didProfileRef':        DID_PROFILE_EV,
        'ecus':                 list(_MERIDIAN_ECU_EV),
        'vehicleCount':         0,
        'fleetIds':             [],
    },
    {
        'modelManifestName':    'MERIDIAN-CRESTWIND',
        'modelManifestVersion': '1',
        'displayName':          'Meridian Crestwind',
        'modelLine':            'Crestwind',
        'vehicleType':          'Sedan',
        'powertrain':           'EV',
        'modelYears':           [2022, 2023, 2026],
        'platform':             'Meridian',
        'productionPhase':      'production',
        'description':          'Meridian Crestwind — full-EV Sedan (D22). No ECM — battery-electric; ECU_ENGINE and ECU_EVAP absent per D23.',
        'decoderManifestRef':   'meridian-crestwind-v1',
        'ecuConfigId':          'ECU-CONFIG-MERIDIAN-EV',
        'didProfileRef':        DID_PROFILE_EV,
        'ecus':                 list(_MERIDIAN_ECU_EV),
        'vehicleCount':         0,
        'fleetIds':             [],
    },
    {
        'modelManifestName':    'MERIDIAN-ZEPHYR',
        'modelManifestVersion': '1',
        'displayName':          'Meridian Zephyr',
        'modelLine':            'Zephyr',
        'vehicleType':          'Van',
        'powertrain':           'EV',
        'modelYears':           [2024, 2025],
        'platform':             'Meridian',
        'productionPhase':      'production',
        'description':          'Meridian Zephyr — full-EV Van (D22). No ECM — battery-electric; ECU_ENGINE and ECU_EVAP absent per D23.',
        'decoderManifestRef':   'meridian-zephyr-v1',
        'ecuConfigId':          'ECU-CONFIG-MERIDIAN-EV',
        'didProfileRef':        DID_PROFILE_EV,
        'ecus':                 list(_MERIDIAN_ECU_EV),
        'vehicleCount':         0,
        'fleetIds':             [],
    },
    {
        'modelManifestName':    'MERIDIAN-AZIMUTH',
        'modelManifestVersion': '1',
        'displayName':          'Meridian Azimuth',
        'modelLine':            'Azimuth',
        'vehicleType':          'Pickup',
        'powertrain':           'EV',  # was HYBRID; all-electric per spec 2026-10-22 Q2 (critical events stage 2 T5.1)
        'modelYears':           [2022, 2025, 2026],
        'platform':             'Meridian',
        'productionPhase':      'production',
        'description':          'Meridian Azimuth — all-electric (spec 2026-10-22 Q2; powertrain EV). ECU set and DID profile are still the pre-Q2 hybrid superset (ECM + BMS + CCU, D23).',
        'decoderManifestRef':   'meridian-azimuth-v1',
        'ecuConfigId':          'ECU-CONFIG-MERIDIAN-HYBRID',
        'didProfileRef':        DID_PROFILE_HYBRID,
        'ecus':                 list(_MERIDIAN_ECU_HYBRID),
        'vehicleCount':         0,
        'fleetIds':             [],
    },
    {
        'modelManifestName':    'MERIDIAN-SIROCCO',
        'modelManifestVersion': '1',
        'displayName':          'Meridian Sirocco',
        'modelLine':            'Sirocco',
        'vehicleType':          'Pickup',
        'powertrain':           'ICE_DIESEL',
        'modelYears':           [2023, 2024],
        'platform':             'Meridian',
        'productionPhase':      'production',
        'description':          'Meridian Sirocco — ICE-diesel Pickup (D22). ECM present (ECU_ENGINE). ECU_EVAP absent — EVAP is gasoline-only per D23/F11/DX30. DPF regen and reductant dosing apply.',
        'decoderManifestRef':   'meridian-sirocco-v1',
        'ecuConfigId':          'ECU-CONFIG-MERIDIAN-ICE-DIESEL',
        'didProfileRef':        DID_PROFILE_ICE_DIESEL,
        'ecus':                 list(_MERIDIAN_ECU_ICE_DIESEL),
        'vehicleCount':         0,
        'fleetIds':             [],
    },
    {
        'modelManifestName':    'MERIDIAN-MISTRAL',
        'modelManifestVersion': '1',
        'displayName':          'Meridian Mistral',
        'modelLine':            'Mistral',
        'vehicleType':          'Sedan',
        'powertrain':           'ICE_GASOLINE',
        'modelYears':           [2023, 2024],
        'platform':             'Meridian',
        'productionPhase':      'production',
        'description':          'Meridian Mistral — ICE-gasoline Sedan (D22). ECM present (ECU_ENGINE + ECU_EVAP). EVAP purge applies; diesel-only procedures absent.',
        'decoderManifestRef':   'meridian-mistral-v1',
        'ecuConfigId':          'ECU-CONFIG-MERIDIAN-ICE-GASOLINE',
        'didProfileRef':        DID_PROFILE_ICE_GASOLINE,
        'ecus':                 list(_MERIDIAN_ECU_ICE_GASOLINE),
        'vehicleCount':         0,
        'fleetIds':             [],
    },
]


def _add_powertrain_if_missing(name, version, powertrain):
    """Add `powertrain` to an existing row that lacks it; ignore if already set (D10).

    Uses attribute_not_exists(powertrain) guard so the call is idempotent and never
    overwrites a powertrain value an operator may have set to something else.
    """
    try:
        table.update_item(
            Key={'pk': f'MODEL#{name}#{version}', 'sk': f'MODEL#{name}'},
            UpdateExpression='SET powertrain = :p',
            ConditionExpression='attribute_exists(pk) AND attribute_not_exists(powertrain)',
            ExpressionAttributeValues={':p': powertrain},
        )
    except ClientError as e:
        if e.response['Error']['Code'] == 'ConditionalCheckFailedException':
            pass  # powertrain already set — fine
        else:
            raise


def _activate_row(t, name, version, ref):
    """Atomically promote one DRAFT row to ACTIVE; ConditionExpression guards status and ref (D10).

    The ConditionExpression `#s = :draft AND decoderManifestRef = :ref` ensures:
    - Only a DRAFT row is promoted (never double-activates or overwrites ACTIVE).
    - The decoder ref hasn't changed since check_activation ran (ref-change guard).
    ConditionalCheckFailedException here means already ACTIVE or ref changed — the caller
    handles it as a skip, not an error.
    """
    t.update_item(
        Key={'pk': f'MODEL#{name}#{version}', 'sk': f'MODEL#{name}'},
        UpdateExpression='SET #s = :active',
        ConditionExpression='#s = :draft AND decoderManifestRef = :ref',
        ExpressionAttributeNames={'#s': 'status'},
        ExpressionAttributeValues={':active': 'ACTIVE', ':draft': 'DRAFT', ':ref': ref},
    )


def load_catalog_attributions():
    """Attribute every row of cms-{stage}-signal-catalog (paginated scan; read-only)."""
    from signal_attribution import attribute_catalog  # noqa: PLC0415
    catalog_table = dynamodb.Table(f'cms-{STAGE}-signal-catalog')
    rows, kwargs = [], {}
    while True:
        page = catalog_table.scan(**kwargs)
        rows.extend(page.get('Items', []))
        key = page.get('LastEvaluatedKey')
        if not key:
            break
        kwargs['ExclusiveStartKey'] = key
    if not rows:
        raise SystemExit(f'cms-{STAGE}-signal-catalog is empty: seed the signal catalog first')
    return attribute_catalog(rows)


def build_item(m, attributions):
    """The DynamoDB item for manifest ``m``. No AWS calls.

    A manifest without a hand-written ``signalCount`` (every Meridian line) gets its
    top-level and per-ECU counts from derive_counts() over ``attributions`` (D21/F9).
    """
    name = m['modelManifestName']
    version = m['modelManifestVersion']
    ecus = [dict(e) for e in m['ecus']]
    item = {
        'pk':                    f'MODEL#{name}#{version}',
        'sk':                    f'MODEL#{name}',
        'modelManifestName':     name,
        'modelManifestVersion':  version,
        'displayName':           m['displayName'],
        'modelLine':             m['modelLine'],
        'platform':              m['platform'],
        'status':                'DRAFT',  # seeds write DRAFT; use --activate to promote (D10)
        'productionPhase':       m['productionPhase'],
        'description':           m['description'],
        'decoderManifestRef':    m['decoderManifestRef'],
        'ecuConfigId':           m['ecuConfigId'],
        'ecus':                  ecus,
        'vehicleCount':          m['vehicleCount'],
        'fleetIds':              m['fleetIds'],
        'createTimestamp':       NOW,
        'updateTimestamp':       NOW,
    }
    if 'signalCount' in m:
        item['signalCount'] = m['signalCount']
    else:
        from signal_attribution import derive_counts  # noqa: PLC0415
        counts = derive_counts(attributions, [e['ecu'] for e in ecus])
        for e in ecus:
            e['signalCount'] = counts.per_ecu[e['ecu']]
        item['signalCount'] = counts.model_signal_count
    # Optional per-manifest fields (Meridian-specific)
    for key in ('powertrain', 'vehicleType', 'modelYears', 'didProfileRef'):
        if key in m:
            item[key] = m[key]
    return item


def put_model(m, attributions):
    """Write ``m`` only if its row doesn't exist yet (fields are initial-only, D10)."""
    item = build_item(m, attributions)
    name, version = item['modelManifestName'], item['modelManifestVersion']
    try:
        table.put_item(
            Item=item,
            ConditionExpression='attribute_not_exists(pk)',
        )
    except ClientError as e:
        if e.response['Error']['Code'] != 'ConditionalCheckFailedException':
            raise
        # Row exists: only backfill powertrain if missing.
        # Never change status, decoderManifestRef, or modelManifestVersion (D10).
        if 'powertrain' in m:
            _add_powertrain_if_missing(name, version, m['powertrain'])
    return name, version


def _activate_all():
    """Check all seed rows; if all pass, promote DRAFT ones to ACTIVE. Exit 2 on any refusal.

    Phase 1 checks ALL models before writing any (D10 — a seed never lowers a model's status,
    and an operator's own DRAFT model stays DRAFT). Phase 2 writes only DRAFT rows whose
    decoderManifestRef still matches what check_activation found.
    """
    _LIB_DIR = os.path.join(_SCRIPTS_DIR, '_lib')
    if _LIB_DIR not in _sys.path:
        _sys.path.insert(0, _LIB_DIR)
    import model_check  # noqa: PLC0415

    decoder_table = dynamodb.Table(f'cms-{STAGE}-decoder-manifest')

    # Phase 1: check ALL before writing any row.
    checked = []
    refusals = []
    for m in MODEL_MANIFESTS:
        name, version = m['modelManifestName'], m['modelManifestVersion']
        try:
            row = model_check.check_activation(table, decoder_table, name, version)
            checked.append((name, version, row))
        except model_check.ActivationRefused as e:
            refusals.append(e)

    if refusals:
        for e in refusals:
            print(f'  \u2717 activation refused: {e}')
        print(f'Activation aborted \u2014 {len(refusals)} refusal(s), zero writes.')
        _sys.exit(2)

    # Phase 2: promote DRAFT rows; skip ACTIVE rows; never touch rows outside MODEL_MANIFESTS.
    activated = 0
    skipped = 0
    raced = []
    for name, version, row in checked:
        if row.get('status') != 'DRAFT':
            skipped += 1
            continue
        ref = row['decoderManifestRef']
        try:
            _activate_row(table, name, version, ref)
            print(f'  \u2705 activated {name} v{version}')
            activated += 1
        except ClientError as e:
            if e.response['Error']['Code'] == 'ConditionalCheckFailedException':
                # The row changed between the check and the write (status or ref): it stays as it is.
                print(f'  \u2717 {name} v{version}: changed since the check (status or ref); not activated')
                raced.append(name)
            else:
                raise

    print(f'Done \u2014 {activated} activated, {skipped} already ACTIVE.')
    if raced:
        print(f'Activation incomplete \u2014 {len(raced)} row(s) changed during the run: {raced}')
        _sys.exit(2)


def main():
    parser = argparse.ArgumentParser(
        description='Seed Meridian model manifests as DRAFT; use --activate to promote to ACTIVE.',
    )
    parser.add_argument(
        '--activate',
        action='store_true',
        help=(
            'After seeding, check activation for all models and promote DRAFT rows to ACTIVE. '
            'If any check fails, prints all refusals and exits 2 with zero writes.'
        ),
    )
    args = parser.parse_args()

    print(f'Seeding cms-{STAGE}-model-manifest...')
    attributions = load_catalog_attributions()
    for m in MODEL_MANIFESTS:
        name, version = put_model(m, attributions)
        print(f'  \u2705 {name} v{version}')
    print(f'Done \u2014 {len(MODEL_MANIFESTS)} model manifests seeded.')

    if args.activate:
        print(f'\nActivating DRAFT rows in cms-{STAGE}-model-manifest...')
        _activate_all()


if __name__ == '__main__':
    main()
