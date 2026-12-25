# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""VSS 6.1 S6 live check, read-only items (spec 2026-12-07-vss-6-1-signal-alignment, tasks.md S6; spec D11).

Live tests (skipped unless ``LIVE_TESTS=1``; CMS staging, us-west-2, profile ``default``; read-only):

1. ``test_manifest_marks_vss_units``: the car's model's published decoder snapshot (``CURRENT_BUILD`` pointer) has a
   ``MANIFEST`` item with ``vssUnits == "6.1"``, and both the processor's rule (``java_vss_units``, a mirror of
   ``DdbSignalNameResolver.vssUnits``) and LKS's (``handler._get_snapshot``) answer NEW for it.
2. ``test_lks_values_in_vss_units``: the car's LKS ``SIGNAL#`` items received after ``VSS_UNITS_SWITCH_MS`` carry
   ``vssUnits == "6.1"``, values in VSS bands, and at least one kPa tire pressure. Needs an LKS campaign on the car
   after the switch (none on staging on 2026-12-14: the table's newest row is 2026-12-12).
   ``test_processor_and_redis_values_in_vss_units``: the processor's frames (``cms-staging-storage-telemetry``) and
   main_api's Redis ``liveSignals`` after the switch carry kPa tire pressures in band. Needs an FWE drive on the car
   after the switch (the P0 file's simulation provides one). ``_convert_signals`` in item 3 runs on hand-built
   samples (read-only constraint).
3. ``test_no_manifest_snapshot_is_old``: a decoder partition with names but no ``MANIFEST`` item resolves UNKNOWN
   (versioned) or OLD (bare base) in both resolvers, and LKS's ``_convert_signals`` changes no value under UNKNOWN.
4. ``test_event_catalog_check_units_vss``: ``align_event_catalog_signals.py --check-units vss`` exits 0.

The ``test_helper_*`` tests run without ``LIVE_TESTS`` and use hand-built items only. Nothing here writes to AWS.

Which sync ID is "the car's": the vehicle-campaign-status table carries no decoder sync ID (``decoderManifestSyncId``
is a coverage-view field built from the pointer, ``data_processing_api.py:4108-4127``), and the processor resolves the
sync ID named by each upload. A car on its model's published build uploads the ``CURRENT_BUILD`` pointer's ``syncId``
(``campaign_manifests.py`` ``_load_base``: model's ``decoderManifestRef`` -> ``DECODER#{base}#1``/``CURRENT_BUILD``),
so that pointer is what this check reads.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from decimal import Decimal

import pytest

# ── Paths ──────────────────────────────────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, "..", ".."))
_DEPLOYMENT = os.path.dirname(_SCRIPTS)
_REPO = os.path.dirname(_DEPLOYMENT)
_SERVICES = os.path.join(_REPO, "services")
_LKS_HANDLER = os.path.join(_SERVICES, "lks_ingest", "handler.py")
_DP_LAMBDA = os.path.join(_SERVICES, "data_processing", "lambda")
_SEED_JSON = os.path.join(_SCRIPTS, "signal_catalog_seed.json")
_STAGING_ENV = os.path.join(_DEPLOYMENT, "config", "staging.env")
_ALIGNER = os.path.join(_SCRIPTS, "align_event_catalog_signals.py")
_PYTHON = os.path.join(_DEPLOYMENT, ".venv", "bin", "python")
for _p in (_SERVICES, _SCRIPTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _shared import lks_items  # noqa: E402  (stdlib only, no I/O at import)

# ── Target ─────────────────────────────────────────────────────────────────
REGION = "us-west-2"
PROFILE = "default"
STAGE = "staging"
CAR = "MRDN0000000000009"
FORBIDDEN_CAR = "MRDN0000000000015"
assert CAR != FORBIDDEN_CAR, f"{FORBIDDEN_CAR} must never be used by this check"

DECODER_TABLE = f"cms-{STAGE}-decoder-manifest"
MODEL_TABLE = f"cms-{STAGE}-model-manifest"
VEHICLES_TABLE = f"cms-{STAGE}-storage-vehicles"
LKS_TABLE = f"cms-{STAGE}-lks-vehicle-state"
# The processor's per-frame output (vehicleId, timestamp), decoded names (review s6 c1 W3): the frames that show a
# real FWE upload decoded to converted values, with range-discriminating fields.
TELEMETRY_TABLE = f"cms-{STAGE}-storage-telemetry"
MAIN_API_PREFIX = f"cms-{STAGE}-ui-FleetAPIFunction"

live = pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1", reason="live staging check: set LIVE_TESTS=1")

# ── Processor rule (mirror of DdbSignalNameResolver) ───────────────────────
# modules/fwe-decode/src/main/java/com/cms/fwedecode/DdbSignalNameResolver.java
NEW, OLD, UNKNOWN = "NEW", "OLD", "UNKNOWN"
_VSS_UNITS_6_1 = "6.1"        # Java :49 VSS_UNITS_6_1
_MANIFEST_SK = "MANIFEST"     # Java :50 MANIFEST_SK
_MAX_SYNC_ID_LENGTH = 128     # Java :43 MAX_SYNC_ID_LENGTH


def _snapshot(items: list[dict]) -> tuple[dict[int, str], bool, bool]:
    """(names, manifest_seen, vss_units) of one partition's items, as Java ``queryByPk`` (:204-240) builds them:
    a name per item with both ``signalId`` and ``fullyQualifiedName``; ``manifest_seen`` iff an item has sk
    ``MANIFEST``; ``vss_units`` iff that item's ``vssUnits`` equals ``"6.1"``."""
    names: dict[int, str] = {}
    seen = vss = False
    for item in items:
        if item.get("signalId") is not None and item.get("fullyQualifiedName") is not None:
            names[int(item["signalId"])] = str(item["fullyQualifiedName"])
        if item.get("sk") == _MANIFEST_SK:
            seen = True
            if item.get("vssUnits") == _VSS_UNITS_6_1:
                vss = True
    return names, seen, vss


def java_vss_units(sync_id: str | None, query_partition) -> str:
    """What a fresh ``DdbSignalNameResolver.vssUnits(sync_id)`` answers (no cache, first call).

    ``query_partition(pk)`` returns every item under *pk* (all pages). Java maps a failed query to an empty snapshot
    (:241-246, then UNKNOWN); here it raises, so a read error isn't mistaken for a verdict.

    - no ``@`` (bare base, including null/empty): OLD, no read (:150)
    - longer than 128: ``resolve`` returns empty without a read (:78-80), not cached -> UNKNOWN (:152)
    - exact ``DECODER#{id}#1`` has names: MANIFEST with marker NEW, without OLD (:105-107, :186-188); no MANIFEST:
      ``noManifest`` (:108-109) sets the recheck time now, so the recheck (:158-168) is inside its cooldown: UNKNOWN
    - exact has no names: base-name fallback or nothing (:117-137); the ID isn't in ``manifestSignals``: UNKNOWN (:152)
    """
    if sync_id is None or "@" not in sync_id:
        return OLD
    if len(sync_id) > _MAX_SYNC_ID_LENGTH:
        return UNKNOWN
    names, seen, vss = _snapshot(query_partition(f"DECODER#{sync_id}#1"))
    if not names:
        return UNKNOWN
    if not seen:
        return UNKNOWN
    return NEW if vss else OLD


def lks_verdict(new_units: bool | None) -> str:
    """LKS ``_get_snapshot``'s ``new_units`` as the Java enum name."""
    return {True: NEW, False: OLD, None: UNKNOWN}[new_units]


def load_lks_handler():
    """services/lks_ingest/handler.py under a unique module name (it adds its own directory to sys.path).
    No AWS call at import: its table and IoT handles are created on first use."""
    spec = importlib.util.spec_from_file_location("lks_ingest_handler_s6", _LKS_HANDLER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def lks_resolve(handler_mod, decoder_table, sync_id: str) -> str:
    """LKS's own verdict for *sync_id*, from an empty cache."""
    handler_mod._name_cache.clear()
    return lks_verdict(handler_mod._get_snapshot(decoder_table, sync_id)[1])


# ── DynamoDB reads ─────────────────────────────────────────────────────────

def query_all(table, **kwargs) -> list[dict]:
    """Every item of a Query, following LastEvaluatedKey, with ConsistentRead."""
    kwargs = dict(kwargs, ConsistentRead=True)
    items: list[dict] = []
    while True:
        resp = table.query(**kwargs)
        items.extend(resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            return items
        kwargs["ExclusiveStartKey"] = last


def scan_all(table, **kwargs) -> list[dict]:
    """Every item of a Scan, following LastEvaluatedKey, with ConsistentRead."""
    kwargs = dict(kwargs, ConsistentRead=True)
    items: list[dict] = []
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            return items
        kwargs["ExclusiveStartKey"] = last


def partition_query(table):
    """``query_partition`` for ``java_vss_units`` over a real boto3 Table."""
    def _q(pk: str) -> list[dict]:
        return query_all(table, KeyConditionExpression="pk = :pk", ExpressionAttributeValues={":pk": pk})
    return _q


_DECODER_PK = re.compile(r"^DECODER#(.+)#1$")


def select_no_manifest_partition(items: list[dict]) -> str | None:
    """A sync ID whose ``DECODER#{id}#1`` partition has name rows and no MANIFEST item. A versioned ID (with ``@``,
    the processor's UNKNOWN case) wins over a bare base (OLD by the pin); ties go to the lowest ID. None if none."""
    parts: dict[str, dict] = {}
    for item in items:
        m = _DECODER_PK.match(str(item.get("pk", "")))
        if not m:
            continue
        p = parts.setdefault(m.group(1), {"names": False, "manifest": False})
        if item.get("signalId") is not None and item.get("fullyQualifiedName") is not None:
            p["names"] = True
        if item.get("sk") == _MANIFEST_SK:
            p["manifest"] = True
    cands = [sid for sid, p in parts.items() if p["names"] and not p["manifest"]]
    if not cands:
        return None
    return sorted(cands, key=lambda s: ("@" not in s, s))[0]


# ── Signal catalog and bands ───────────────────────────────────────────────

# (VSS path, the seed's unit, low, high). Bands that exclude the old unit where they can: tire pressure 150-400 kPa
# (old PSI 20-60), temperatures below 150 °C (old engine °F runs 180-230). Speed and distance can't exclude the old
# unit by range (mph and miles are inside km/h and m ranges), so those rows rely on the marker plus a sanity band.
BAND_SPECS: tuple[tuple[str, str, float, float], ...] = (
    ("Vehicle.Speed", "km/h", 0.0, 300.0),
    ("Vehicle.TraveledDistance", "m", 0.0, 2.0e9),
    ("Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure", "kPa", 150.0, 400.0),
    ("Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.Pressure", "kPa", 150.0, 400.0),
    ("Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.Pressure", "kPa", 150.0, 400.0),
    ("Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.Pressure", "kPa", 150.0, 400.0),
    ("Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.AirTemperature", "Celsius", -40.0, 150.0),
    ("Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.AirTemperature", "Celsius", -40.0, 150.0),
    ("Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.AirTemperature", "Celsius", -40.0, 150.0),
    ("Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.AirTemperature", "Celsius", -40.0, 150.0),
    ("Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature", "Celsius", -40.0, 150.0),
    ("Vehicle.Exterior.AirTemperature", "Celsius", -60.0, 70.0),
)
# The subset main_api's live-state route is checked on (brief: speed and tire pressure).
API_BAND_PATHS = frozenset(p for p, u, _, _ in BAND_SPECS if p == "Vehicle.Speed" or u == "kPa")


def load_seed() -> list[dict]:
    with open(_SEED_JSON, encoding="utf-8") as fh:
        return json.load(fh)


def signal_for_path(rows: list[dict], vss_path: str, unit: str) -> int:
    """The one signal ID the seed gives *vss_path* (rows repeat per json_field). Raises when the path has no row,
    several IDs, or a unit other than *unit*."""
    hits = [r for r in rows if r.get("vss_path") == vss_path and r.get("signal_id")]
    ids = {int(r["signal_id"]) for r in hits}
    if len(ids) != 1:
        raise LookupError(f"seed has {sorted(ids) or 'no'} signal IDs for {vss_path}")
    units = {r.get("unit") for r in hits}
    if units != {unit}:
        raise LookupError(f"seed unit for {vss_path} is {sorted(map(str, units))}, expected {unit}")
    return ids.pop()


def band_table(rows: list[dict]) -> dict[int, tuple[str, str, float, float]]:
    """{signal_id: (path, unit, low, high)} for every BAND_SPECS row, IDs from the seed."""
    return {signal_for_path(rows, p, u): (p, u, lo, hi) for p, u, lo, hi in BAND_SPECS}


def in_band(value, low: float, high: float) -> bool:
    """True when *value* is a number (not a bool) within [low, high]."""
    if isinstance(value, bool):
        return False
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return low <= v <= high


def read_switch_ms(path: str = _STAGING_ENV) -> int:
    """``VSS_UNITS_SWITCH_MS`` from staging.env (the last uncommented assignment)."""
    found = None
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            m = re.match(r"^\s*VSS_UNITS_SWITCH_MS\s*=\s*(\d+)\s*$", line)
            if m:
                found = int(m.group(1))
    if found is None:
        raise LookupError(f"VSS_UNITS_SWITCH_MS not set in {path}")
    return found


def check_lks_items(items: list[dict], bands: dict, switch_ms: int) -> tuple[list[str], list[str], list[int]]:
    """(failures, checked, skipped IDs) for the car's LKS SIGNAL# items received after *switch_ms*."""
    by_id: dict[int, dict] = {}
    for item in items:
        sk = str(item.get(lks_items.STATE_SK, ""))
        if sk.startswith(lks_items.SIGNAL_SK_PREFIX) and sk[len(lks_items.SIGNAL_SK_PREFIX):].isdigit():
            by_id[int(sk[len(lks_items.SIGNAL_SK_PREFIX):])] = item
    failures, checked, skipped = [], [], []
    for sid, (path, unit, lo, hi) in sorted(bands.items()):
        item = by_id.get(sid)
        if item is None or int(item.get(lks_items.F_RECEIVED_AT, 0)) <= switch_ms:
            skipped.append(sid)
            continue
        value = item.get(lks_items.F_VALUE)
        checked.append(f"{sid} {path}={value} {unit}")
        if item.get(lks_items.F_VSS_UNITS) != lks_items.VSS_UNITS_MARKER:
            failures.append(f"{sid} {path}: no vssUnits marker (receivedAt {item.get(lks_items.F_RECEIVED_AT)})")
        if not in_band(value, lo, hi):
            failures.append(f"{sid} {path}={value} outside {lo}-{hi} {unit}")
    return failures, checked, skipped


# Processor-frame fields that a range can tell from the old unit (review s6 c1 W3): kPa tire pressures (old PSI
# 20-60) and warm coolant (> 66 °C; old °F 150-280 would read > 150). Speed/odometer can't, so they aren't here.
FRAME_DISCRIMINATING: tuple[tuple[str, float, float], ...] = (
    ("tire_pressure_fl", 150.0, 400.0), ("tire_pressure_fr", 150.0, 400.0),
    ("tire_pressure_rl", 150.0, 400.0), ("tire_pressure_rr", 150.0, 400.0),
)
FRAME_BANDED: tuple[tuple[str, float, float], ...] = FRAME_DISCRIMINATING + (
    ("coolant_temp", -40.0, 149.9), ("tire_temp_fl", -40.0, 149.9), ("speed", 0.0, 300.0),
)


def check_frames(frames: list[dict]) -> tuple[list[str], list[str]]:
    """(failures, discriminating checked) for processor frames: every banded field present is in band, and the
    discriminating ones are listed (the caller requires at least one)."""
    failures, disc = [], []
    disc_fields = {f for f, _, _ in FRAME_DISCRIMINATING}
    for fr in frames:
        for field, lo, hi in FRAME_BANDED:
            if field not in fr:
                continue
            if not in_band(fr[field], lo, hi):
                failures.append(f"frame {fr.get('timestamp')} {field}={fr[field]} outside {lo}-{hi}")
            elif field in disc_fields:
                disc.append(f"{fr.get('timestamp')} {field}={fr[field]}")
    return failures, disc


def lks_marker_failures(items: list[dict], switch_ms: int) -> tuple[list[str], int]:
    """(rows after the switch without the 6.1 marker, count of SIGNAL# rows after the switch): every LKS value the
    release writes after the switch carries the marker, banded or not."""
    bad, n = [], 0
    for item in items:
        sk = str(item.get(lks_items.STATE_SK, ""))
        if not sk.startswith(lks_items.SIGNAL_SK_PREFIX) or int(item.get(lks_items.F_RECEIVED_AT, 0)) <= switch_ms:
            continue
        n += 1
        if item.get(lks_items.F_VSS_UNITS) != lks_items.VSS_UNITS_MARKER:
            bad.append(f"{sk} receivedAt {item.get(lks_items.F_RECEIVED_AT)}: no vssUnits marker")
    return bad, n


def redis_entries_after(signals: list[dict], switch_ms: int) -> list[dict]:
    """main_api liveSignals entries that came from Redis (LKS-merged ones carry ``source: last-known-state``,
    index.py:1449-1541) with a per-signal time after the switch (review s6 c1 W4)."""
    return [s for s in signals if s.get("source") != "last-known-state" and int(s.get("timestamp") or 0) > switch_ms]


FALLBACK_PROBE_SUFFIX = "@s6-fallback-probe"


# ── Live fixtures ──────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def session():
    import boto3  # noqa: PLC0415  (no AWS session at import)
    return boto3.Session(profile_name=PROFILE, region_name=REGION)


@pytest.fixture(scope="module")
def ddb(session):
    return session.resource("dynamodb")


@pytest.fixture(scope="module")
def decoder_table(ddb):
    return ddb.Table(DECODER_TABLE)


@pytest.fixture(scope="module")
def car_sync_id(ddb, decoder_table) -> str:
    """The car's model's published decoder sync ID (see module docstring)."""
    vehicle = ddb.Table(VEHICLES_TABLE).get_item(Key={"vehicleId": CAR}, ConsistentRead=True).get("Item")
    assert vehicle, f"{CAR} has no row in {VEHICLES_TABLE}"
    model = vehicle.get("modelManifestName")
    assert model, f"{CAR} has no modelManifestName"
    if _DP_LAMBDA not in sys.path:
        sys.path.insert(0, _DP_LAMBDA)
    import campaign_validation  # noqa: PLC0415
    refs = campaign_validation.select_active_models(scan_all(ddb.Table(MODEL_TABLE)))
    base = refs.get(model)
    assert base, f"model {model} has no ACTIVE row with a decoderManifestRef in {MODEL_TABLE}"
    ptr = decoder_table.get_item(Key={"pk": f"DECODER#{base}#1", "sk": "CURRENT_BUILD"},
                                 ConsistentRead=True).get("Item")
    assert ptr and ptr.get("syncId"), f"decoder manifest {base} has no CURRENT_BUILD pointer"
    return str(ptr["syncId"])


@pytest.fixture(scope="module")
def lks_handler():
    return load_lks_handler()


# ── Live tests ─────────────────────────────────────────────────────────────

@live
def test_manifest_marks_vss_units(decoder_table, car_sync_id, lks_handler):
    manifest = decoder_table.get_item(Key={"pk": f"DECODER#{car_sync_id}#1", "sk": _MANIFEST_SK},
                                      ConsistentRead=True).get("Item")
    assert manifest is not None, f"{car_sync_id}: no MANIFEST item"
    assert manifest.get("vssUnits") == _VSS_UNITS_6_1, (
        f"{car_sync_id}: no vssUnits on MANIFEST (got {manifest.get('vssUnits')!r}); the release's manifests "
        "aren't published yet")
    proc = java_vss_units(car_sync_id, partition_query(decoder_table))
    lks = lks_resolve(lks_handler, decoder_table, car_sync_id)
    assert (proc, lks) == (NEW, NEW), f"{car_sync_id}: processor rule {proc}, LKS {lks}; both should be NEW"


@live
def test_lks_values_in_vss_units(ddb):
    bands = band_table(load_seed())
    switch_ms = read_switch_ms()
    items = query_all(ddb.Table(LKS_TABLE),
                      KeyConditionExpression="#pk = :vin AND begins_with(#sk, :sig)",
                      ExpressionAttributeNames={"#pk": lks_items.STATE_PK, "#sk": lks_items.STATE_SK},
                      ExpressionAttributeValues={":vin": CAR, ":sig": lks_items.SIGNAL_SK_PREFIX})
    failures, checked, skipped = check_lks_items(items, bands, switch_ms)
    print(f"LKS checked: {checked}; skipped (no row after {switch_ms}): {skipped}")
    assert not failures, f"{CAR} LKS: " + "; ".join(failures)
    bad, n_after = lks_marker_failures(items, switch_ms)
    print(f"LKS SIGNAL# rows after the switch: {n_after}")
    assert not bad, f"{CAR} LKS: " + "; ".join(bad)
    assert n_after >= 1, (f"{CAR} LKS: no SIGNAL# row written after {switch_ms}: LKS writes only while an LKS "
                          "campaign runs on the car")
    # A marker alone is the code under test; a kPa tire pressure tells a conversion from none (review s6 c2 W1).
    assert any(" kPa" in c for c in checked), (
        f"{CAR} LKS: no tire pressure (196/199/202/205) written after {switch_ms}; checked {checked}")


@live
def test_processor_and_redis_values_in_vss_units(session, ddb):
    bands = band_table(load_seed())
    switch_ms = read_switch_ms()
    # The processor's decoded frames for a real FWE upload after the switch (review s6 c1 W3).
    from boto3.dynamodb.conditions import Key  # noqa: PLC0415
    frames = query_all(ddb.Table(TELEMETRY_TABLE),
                       KeyConditionExpression=Key("vehicleId").eq(CAR) & Key("timestamp").gt(switch_ms))
    frames = [f for f in frames if f.get("source") == "fleetwise"]
    f_fail, f_disc = check_frames(frames)
    print(f"processor frames after the switch: {len(frames)}; discriminating values: {len(f_disc)} "
          f"(e.g. {f_disc[:4]})")
    assert not f_fail, f"{CAR} processor frames: " + "; ".join(f_fail[:10])
    assert f_disc, f"{CAR}: no FWE frame after {switch_ms} with a kPa tire pressure"

    # main_api's live-state path: GET /api/v1/vehicles/{id} (index.py:8784) builds body.vehicle.liveSignals from
    # Redis merged with LKS (index.py:1375-1545), converted to VSS before the response. Read-only route.
    lam = session.client("lambda")
    fns, kw = [], {"MaxItems": 50}
    while True:
        resp = lam.list_functions(**kw)
        fns += [f["FunctionName"] for f in resp.get("Functions", []) if f["FunctionName"].startswith(MAIN_API_PREFIX)]
        if not resp.get("NextMarker"):
            break
        kw["Marker"] = resp["NextMarker"]
    assert len(fns) == 1, f"expected one {MAIN_API_PREFIX}* Lambda, found {fns}"
    from script_principal import script_claims  # noqa: PLC0415
    path = f"/api/v1/vehicles/{CAR}"
    event = {"httpMethod": "GET", "path": path, "resource": path, "headers": {}, "queryStringParameters": None,
             "pathParameters": None, "body": None,
             "requestContext": {"authorizer": {"claims": script_claims("vss61-s6-live")}}}
    r = lam.invoke(FunctionName=fns[0], Payload=json.dumps(event).encode())
    payload = json.loads(r["Payload"].read())
    assert not r.get("FunctionError"), f"main_api error: {payload}"
    assert payload.get("statusCode") == 200, f"main_api GET {path}: {payload.get('statusCode')} {payload.get('body')}"
    signals = (json.loads(payload["body"]).get("vehicle") or {}).get("liveSignals") or []
    api_bands = {sid: b for sid, b in bands.items() if b[0] in API_BAND_PATHS}
    api_fail, api_checked = [], []
    redis_disc = [s for s in redis_entries_after(signals, switch_ms)
                  if (api_bands.get(s.get("signalId")) or ("", ""))[1] == "kPa"]
    for s in signals:
        b = api_bands.get(s.get("signalId"))
        if b is None:
            continue
        api_checked.append(f"{s['signalId']} {b[0]}={s.get('value')}")
        if not in_band(s.get("value"), b[2], b[3]):
            api_fail.append(f"{s['signalId']} {b[0]}={s.get('value')} outside {b[2]}-{b[3]} {b[1]}")
    print(f"main_api checked: {api_checked}")
    assert not api_fail, f"{CAR} main_api liveSignals: " + "; ".join(api_fail)
    assert api_checked, f"{CAR} main_api liveSignals has no speed or tire-pressure signal (Redis meta empty?)"
    print(f"main_api Redis kPa entries after the switch: {[(s['signalId'], s.get('value')) for s in redis_disc]}")
    assert redis_disc, f"{CAR} main_api liveSignals: no Redis tire pressure written after {switch_ms}"


@live
def test_no_manifest_snapshot_is_old(decoder_table, lks_handler, car_sync_id):
    # The fallback case S6 names (review s6 c1 W5): a versioned ID with no partition of its own, served by its base's
    # names (Java :117-137; LKS _get_snapshot's fallback). Always available read-only: the probe ID doesn't exist.
    probe = car_sync_id.rsplit("@", 1)[0] + FALLBACK_PROBE_SUFFIX
    assert not query_all(decoder_table, KeyConditionExpression="pk = :pk",
                         ExpressionAttributeValues={":pk": f"DECODER#{probe}#1"}), f"{probe} unexpectedly exists"
    base_items = partition_query(decoder_table)(f"DECODER#{car_sync_id.rsplit('@', 1)[0]}#1")
    assert any(i.get("signalId") is not None and i.get("fullyQualifiedName") is not None for i in base_items), (
        f"{probe}: its base partition has no name rows, so this is the absent case, not the fallback")
    p_proc = java_vss_units(probe, partition_query(decoder_table))
    p_lks = lks_resolve(lks_handler, decoder_table, probe)
    assert (p_proc, p_lks) == (UNKNOWN, UNKNOWN), f"{probe}: processor rule {p_proc}, LKS {p_lks}; both UNKNOWN"
    h = lks_handler
    p_out = h._convert_signals([h.SignalValue(66, "double_value", 60.0), h.SignalValue(1402, "double_value", 12.5)],
                               None, probe)
    assert [(x.id, x.value) for x in p_out] == [(1402, 12.5)], f"{probe}: _convert_signals gave {p_out}"

    # Extra: a names-without-MANIFEST partition (a read mid-write), when staging has one.
    items = scan_all(decoder_table, ProjectionExpression="pk, sk, signalId, fullyQualifiedName")
    sync_id = select_no_manifest_partition(items)
    if sync_id is None:
        print(f"no decoder partition in {DECODER_TABLE} has names without a MANIFEST item (mid-write case not run)")
        return
    proc = java_vss_units(sync_id, partition_query(decoder_table))
    lks = lks_resolve(lks_handler, decoder_table, sync_id)
    want = UNKNOWN if "@" in sync_id else OLD
    assert (proc, lks) == (want, want), f"{sync_id}: processor rule {proc}, LKS {lks}; both should be {want}"

    SV = lks_handler.SignalValue
    other = 1402  # Vehicle.CMS.EV.BatteryCoolantTemp, °C in the seed: no conversion entry
    assert other not in lks_handler.vss_units.CONVERSIONS and 66 in lks_handler.vss_units.CONVERSIONS
    samples = [SV(id=66, field="double_value", value=60.0), SV(id=other, field="double_value", value=12.5)]
    out = lks_handler._convert_signals(samples, None if want == UNKNOWN else False, sync_id)
    if want == UNKNOWN:
        # Unknown units: a conversion-ID sample is dropped (handler.py _convert_signals), every other value is kept
        # as it came in. Nothing is converted.
        assert [(s.id, s.value) for s in out] == [(other, 12.5)], f"{sync_id}: _convert_signals gave {out}"
    else:
        # A bare base is OLD by the pin: D11 converts its samples; only the non-conversion ID passes unchanged.
        assert (other, 12.5) in [(s.id, s.value) for s in out], f"{sync_id}: _convert_signals gave {out}"


@live
def test_event_catalog_check_units_vss():
    proc = subprocess.run(
        [_PYTHON, _ALIGNER, "--check-units", "vss", "--region", REGION, "--profile", PROFILE],
        cwd=_REPO, capture_output=True, text=True, timeout=600, check=False)
    assert proc.returncode == 0, f"--check-units vss exited {proc.returncode}\n{proc.stdout[-4000:]}\n{proc.stderr[-4000:]}"


# ── Offline helper tests (no AWS) ──────────────────────────────────────────

class _FakeTable:
    """``query``/``scan`` over hand-built items, two items per page, recording each call's kwargs."""

    def __init__(self, items: list[dict]):
        self.items = items
        self.calls: list[dict] = []

    def _page(self, matched: list[dict], kwargs: dict) -> dict:
        self.calls.append(dict(kwargs))
        start = int(kwargs.get("ExclusiveStartKey", {}).get("i", 0))
        resp = {"Items": matched[start:start + 2]}
        if start + 2 < len(matched):
            resp["LastEvaluatedKey"] = {"i": start + 2}
        return resp

    def query(self, **kwargs):
        pk = kwargs["ExpressionAttributeValues"][":pk"]
        return self._page([i for i in self.items if i["pk"] == pk], kwargs)

    def scan(self, **kwargs):
        return self._page(list(self.items), kwargs)


def _part(sync_id: str, n: int = 3, manifest: dict | None = None) -> list[dict]:
    pk = f"DECODER#{sync_id}#1"
    rows = [{"pk": pk, "sk": f"SIGNAL_NAME#{i:05d}", "signalId": Decimal(i), "fullyQualifiedName": f"Vehicle.S{i}"}
            for i in range(1, n + 1)]
    if manifest is not None:
        rows.append({"pk": pk, "sk": "MANIFEST", **manifest})
    return rows


_CASES = {
    "m@new": (_part("m@new", manifest={"vssUnits": "6.1"}), NEW),
    "m@old": (_part("m@old", manifest={"syncId": "m@old"}), OLD),
    "m@other": (_part("m@other", manifest={"vssUnits": "6.0"}), OLD),
    "m@nomanifest": (_part("m@nomanifest"), UNKNOWN),
    "m@absent": ([], UNKNOWN),
    "m": (_part("m", manifest={"vssUnits": "6.1"}), OLD),  # bare base: the pin, whatever its MANIFEST says
}


@pytest.mark.parametrize("sync_id", sorted(_CASES))
def test_helper_java_rule(sync_id):
    items, want = _CASES[sync_id]
    assert java_vss_units(sync_id, partition_query(_FakeTable(items))) == want


def test_helper_java_rule_edges():
    q = partition_query(_FakeTable(_part("x@" + "a" * 200, manifest={"vssUnits": "6.1"})))
    assert java_vss_units("x@" + "a" * 200, q) == UNKNOWN
    assert java_vss_units(None, q) == OLD
    assert java_vss_units("", q) == OLD


@pytest.mark.parametrize("sync_id", sorted(_CASES))
def test_helper_java_rule_matches_lks(sync_id):
    items, want = _CASES[sync_id]
    table = _FakeTable(items)
    assert lks_resolve(load_lks_handler(), table, sync_id) == java_vss_units(sync_id, partition_query(table)) == want


def test_helper_query_all_follows_pages_consistently():
    table = _FakeTable(_part("p@1", n=5, manifest={"vssUnits": "6.1"}))
    got = partition_query(table)("DECODER#p@1#1")
    assert len(got) == 6 and len(table.calls) == 3
    assert all(c["ConsistentRead"] is True for c in table.calls)
    assert len(scan_all(_FakeTable(_part("p@2", n=4)))) == 4


def test_helper_select_no_manifest_partition():
    items = (_part("a@1", manifest={"vssUnits": "6.1"}) + _part("bare") + _part("z@2") + _part("c@3")
             + [{"pk": "DECODER#ptr#1", "sk": "CURRENT_BUILD", "syncId": "ptr@9"}, {"pk": "OTHER#x", "sk": "y"}])
    assert select_no_manifest_partition(items) == "c@3"
    assert select_no_manifest_partition(_part("bare") + _part("a@1", manifest={})) == "bare"
    assert select_no_manifest_partition(_part("a@1", manifest={})) is None


def test_helper_seed_lookup():
    rows = load_seed()
    assert signal_for_path(rows, "Vehicle.Speed", "km/h") == 66
    bands = band_table(rows)
    assert {sid for sid, b in bands.items() if b[1] == "kPa"} == {196, 199, 202, 205}
    with pytest.raises(LookupError):
        signal_for_path(rows, "Vehicle.Speed", "mph")
    with pytest.raises(LookupError):
        signal_for_path(rows, "Vehicle.No.Such.Path", "m")


def test_helper_bands():
    assert in_band(Decimal("230.5"), 150, 400) and in_band(150, 150, 400) and in_band(400, 150, 400)
    assert not in_band(32.0, 150, 400)       # old PSI
    assert not in_band(200.0, -40, 150)      # old °F coolant
    assert not in_band(True, 0, 300) and not in_band(None, 0, 300) and not in_band("x", 0, 300)


def _sig(sid: int, value, received: int, marked: bool = True) -> dict:
    item = {"vin": CAR, "sk": f"SIGNAL#{sid}", "value": Decimal(str(value)), "receivedAt": Decimal(received)}
    if marked:
        item["vssUnits"] = "6.1"
    return item


def test_helper_check_lks_items():
    bands = band_table(load_seed())
    ok = [_sig(66, 50, 2000), _sig(196, 230, 2000), _sig(199, 32, 500, marked=False), {"vin": CAR, "sk": "SYNC"}]
    failures, checked, skipped = check_lks_items(ok, bands, switch_ms=1000)
    assert not failures and len(checked) == 2 and 199 in skipped
    bad = [_sig(196, 32, 2000), _sig(202, 230, 2000, marked=False)]
    failures, _, _ = check_lks_items(bad, bands, switch_ms=1000)
    assert any("196" in f and "outside" in f for f in failures)
    assert any("202" in f and "no vssUnits" in f for f in failures)


def test_helper_switch_ms(tmp_path):
    env = tmp_path / "s.env"
    env.write_text("# VSS_UNITS_SWITCH_MS=1\nVSS_UNITS_SWITCH_MS=1797198316000\n")
    assert read_switch_ms(str(env)) == 1797198316000
    assert read_switch_ms() > 0


def test_helper_lks_unknown_converts_nothing():
    h = load_lks_handler()
    out = h._convert_signals([h.SignalValue(66, "double_value", 60.0), h.SignalValue(1402, "double_value", 12.5)],
                             None, "m@nomanifest")
    assert [(s.id, s.value) for s in out] == [(1402, 12.5)]


def test_helper_check_frames():
    good = [{"timestamp": 1, "tire_pressure_fl": Decimal("221.3"), "coolant_temp": Decimal("66.6"), "speed": 0}]
    f, d = check_frames(good)
    assert f == [] and len(d) == 1
    f, d = check_frames([{"timestamp": 2, "tire_pressure_fl": Decimal("32.1")}])          # old PSI
    assert f and not d
    f, _ = check_frames([{"timestamp": 3, "coolant_temp": Decimal("212")}])               # old °F
    assert f
    assert check_frames([{"timestamp": 4, "speed": 50}]) == ([], [])                       # not discriminating


def test_helper_lks_marker_failures():
    items = [_sig(150, 0, 2000), _sig(156, 1, 2000, marked=False), _sig(66, 5, 500, marked=False),
             {"vin": CAR, "sk": "SYNC"}]
    bad, n = lks_marker_failures(items, 1000)
    assert n == 2 and len(bad) == 1 and "SIGNAL#156" in bad[0]


def test_helper_redis_entries_after():
    sigs = [{"signalId": 196, "timestamp": 2000}, {"signalId": 199, "timestamp": 2000, "source": "last-known-state"},
            {"signalId": 202, "timestamp": 500}]
    assert [s["signalId"] for s in redis_entries_after(sigs, 1000)] == [196]


def test_helper_fallback_probe_is_unknown():
    # Exact partition empty, base has names: UNKNOWN in both resolvers (Java :117-137, handler._get_snapshot).
    table = _FakeTable(_part("m", manifest={"vssUnits": "6.1"}))
    probe = "m" + FALLBACK_PROBE_SUFFIX
    assert java_vss_units(probe, partition_query(table)) == UNKNOWN
    assert lks_resolve(load_lks_handler(), table, probe) == UNKNOWN


def test_helper_lks_requires_kpa_row():
    checked_speed_only = check_lks_items([_sig(66, 50, 2000)], band_table(load_seed()), 1000)[1]
    assert not any(" kPa" in c for c in checked_speed_only)
    checked_kpa = check_lks_items([_sig(196, 230, 2000)], band_table(load_seed()), 1000)[1]
    assert any(" kPa" in c for c in checked_kpa)
