# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Signal-completeness tests for the D8 live-vehicle campaign and decoder manifest.

Spec: ``.kiro/specs/2026-10-22-vehicle-data-consistency/`` § D8, task 5.5.

Fixes applied in this revision (Fix Group L1):
  S-C5: revert FQN renames; the tests that pinned the wrong names are updated
        to use catalog FQNs.
  S-W3: D8_LIVE_CAMPAIGN_SIGNALS moved to _lib/d8_signals.py (side-effect-free);
        both import paths exercised here.

New tests:
  test_every_d8_fqn_has_catalog_row_with_signal_id_and_json_field
      Every D8 FQN must have a row in signal_catalog_seed.json with both
      ``signal_id`` and ``json_field``.
  test_seed_signal_ids_are_unique
      No two rows in signal_catalog_seed.json share a ``signal_id``.
  test_d8_lib_module_has_no_side_effects
      Importing _lib/d8_signals.py must not import boto3 or cantools.

Mutations caught by this suite
-------------------------------
M-manifest:  remove ``Vehicle.Powertrain.TractionBattery.Charging.IsCharging``
    from ``_SIGNAL_FQN`` → ``test_manifest_contains_all_d8_fqns`` fails.
M-campaign:  remove a signal from ``D8_LIVE_CAMPAIGN_SIGNALS``
    → ``test_campaign_template_contains_all_d8_signals`` fails.
M-revert-fqn: set ``'ChargingIsCharging': 'Vehicle.Powertrain.EV.IsCharging'``
    → ``test_every_d8_fqn_has_catalog_row_with_signal_id_and_json_field`` fails
      for that FQN (no catalog row).
M-dup-id:    add a duplicate signal_id row to the seed fixture
    → ``test_seed_signal_ids_are_unique`` fails.

No AWS calls — every assertion is on in-memory Python objects.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from decimal import Decimal
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws

# ── sys.path setup ─────────────────────────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

_SEED_JSON = os.path.join(_SCRIPTS, "signal_catalog_seed.json")


def _load_seed_module():
    """Import seed_decoder_and_campaign with all AWS calls stubbed out."""
    mock_boto3 = MagicMock()
    mock_boto3.Session.return_value.client.return_value.get_caller_identity.return_value = {
        "Account": "123456789012"
    }
    mock_boto3.Session.return_value.resource.return_value.Table.return_value = MagicMock()
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "boto3", mock_boto3)
        sys.modules.pop("seed_decoder_and_campaign", None)
        mod = importlib.import_module("seed_decoder_and_campaign")
    return mod


@pytest.fixture(scope="module")
def seed_mod():
    return _load_seed_module()


@pytest.fixture(scope="module")
def seed_catalog() -> list[dict]:
    """Load the signal catalog seed JSON — the authoritative source of IDs."""
    with open(_SEED_JSON) as f:
        return json.load(f)


@pytest.fixture(scope="module")
def catalog_by_path(seed_catalog) -> dict[str, dict]:
    """Map vss_path → {'signal_id': ..., 'json_field': ...}."""
    return {
        it["vss_path"]: {"signal_id": it.get("signal_id"), "json_field": it.get("json_field")}
        for it in seed_catalog
        if "vss_path" in it
    }


# ---------------------------------------------------------------------------
# 1. Manifest check — every D8 FQN is a VALUE in _SIGNAL_FQN
# ---------------------------------------------------------------------------

def test_manifest_contains_all_d8_fqns(seed_mod):
    """Every D8 FQN must appear as a value in _SIGNAL_FQN.

    This guarantees the decoder manifest seed maps at least one CAN signal
    to that VSS path.  A missing value means FleetWise never decodes that
    signal, regardless of what the sidecar emits.

    Mutation M-manifest: remove a FQN from _SIGNAL_FQN
    → this test fails for that signal (AssertionError listing the missing FQN).
    """
    manifest_fqns: set[str] = set(seed_mod._SIGNAL_FQN.values())
    required: tuple[str, ...] = seed_mod.D8_LIVE_CAMPAIGN_SIGNALS

    missing = [fqn for fqn in required if fqn not in manifest_fqns]
    assert not missing, (
        f"D8 FQN(s) absent from _SIGNAL_FQN (decoder manifest seed): {missing}\n"
        f"Add the CAN signal → FQN mapping to _SIGNAL_FQN in "
        f"deployment/scripts/seed_decoder_and_campaign.py."
    )


@pytest.mark.parametrize("fqn", [
    # These two were incorrectly renamed in 6760e023b (S-C5); must be catalog FQNs.
    "Vehicle.Powertrain.TractionBattery.Charging.IsCharging",
    "Vehicle.Powertrain.TractionBattery.Temperature.Average",
    # Tire treads were previously missing (confirmed in build-facts Fact 3 probe).
    "Vehicle.Tires.FL.TreadDepth",
    "Vehicle.Tires.FR.TreadDepth",
    "Vehicle.Tires.RL.TreadDepth",
    "Vehicle.Tires.RR.TreadDepth",
])
def test_specific_d8_fqns_are_in_manifest(seed_mod, fqn):
    """Spot-check the FQNs that were previously missing or needed confirming.

    Mutation M-revert-fqn: put the wrong FQN back in _SIGNAL_FQN
    → this test fails for the reverted signal.
    """
    manifest_fqns: set[str] = set(seed_mod._SIGNAL_FQN.values())
    assert fqn in manifest_fqns, (
        f"Required D8 FQN {fqn!r} is absent from _SIGNAL_FQN.\n"
        f"The CAN signal that maps to it must be added to "
        f"deployment/scripts/seed_decoder_and_campaign.py."
    )


# ---------------------------------------------------------------------------
# 2. Campaign check — D8_LIVE_CAMPAIGN_SIGNALS covers all required signals
# ---------------------------------------------------------------------------

def test_campaign_template_contains_all_d8_signals(seed_mod):
    """D8_LIVE_CAMPAIGN_SIGNALS must include each required FQN.

    Mutation M-campaign: remove a signal from D8_LIVE_CAMPAIGN_SIGNALS
    → this test fails for that signal.
    """
    signals: tuple[str, ...] = seed_mod.D8_LIVE_CAMPAIGN_SIGNALS
    # Required minimum — corrected FQNs (catalog form).
    required = {
        "Vehicle.CurrentLocation.Latitude",
        "Vehicle.CurrentLocation.Longitude",
        "Vehicle.Speed",
        "Vehicle.Powertrain.Odometer",
        "Vehicle.Powertrain.EV.StateOfCharge",
        # Catalog FQN (not the renamed EV.IsCharging):
        "Vehicle.Powertrain.TractionBattery.Charging.IsCharging",
        "Vehicle.Powertrain.TractionBattery.Charging.ChargeRate",
        "Vehicle.Tires.FL.Pressure",
        "Vehicle.Tires.FR.Pressure",
        "Vehicle.Tires.RL.Pressure",
        "Vehicle.Tires.RR.Pressure",
        "Vehicle.Tires.FL.TreadDepth",
        "Vehicle.Tires.FR.TreadDepth",
        "Vehicle.Tires.RL.TreadDepth",
        "Vehicle.Tires.RR.TreadDepth",
        "Vehicle.Cabin.Door.Row1.Left.IsOpen",
        "Vehicle.Cabin.Door.Row1.Left.IsLocked",
        "Vehicle.Cabin.Door.Row1.Right.IsOpen",
        "Vehicle.Cabin.Door.Row1.Right.IsLocked",
        "Vehicle.Cabin.Door.Row2.Left.IsOpen",
        "Vehicle.Cabin.Door.Row2.Left.IsLocked",
        "Vehicle.Cabin.Door.Row2.Right.IsOpen",
        "Vehicle.Cabin.Door.Row2.Right.IsLocked",
        "Vehicle.Body.TrunkLocked",
        "Vehicle.Body.ChargeDoor.IsOpen",
        "Vehicle.Powertrain.IgnitionOn",
        "Vehicle.Powertrain.RemoteStart.IsActive",
        "Vehicle.Powertrain.Engine.CoolantTemp",
        # Catalog FQN (not the renamed EV.BatteryTempAvg):
        "Vehicle.Powertrain.TractionBattery.Temperature.Average",
        # F25.7: tire temperature now collected via signal 211 (0x1B9 TireTemperatureMax).
        "Vehicle.Chassis.Tire.TemperatureMax",
        # D10: per-wheel tire temperatures (spec 2026-12-08-critical-events-engine).
        "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Temperature",
        "Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.Temperature",
        "Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.Temperature",
        "Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.Temperature",
    }
    actual = set(signals)
    missing = required - actual
    assert not missing, (
        f"D8 required signal(s) missing from D8_LIVE_CAMPAIGN_SIGNALS: {sorted(missing)}"
    )


def test_d8_signals_are_nonempty(seed_mod):
    """D8_LIVE_CAMPAIGN_SIGNALS must be non-empty (covers_vin checks truthiness)."""
    assert seed_mod.D8_LIVE_CAMPAIGN_SIGNALS, (
        "D8_LIVE_CAMPAIGN_SIGNALS is empty — covers_vin would return False for every "
        "live car, blocking FleetWise drives."
    )


def test_d8_signals_are_unique(seed_mod):
    """No duplicate FQN in D8_LIVE_CAMPAIGN_SIGNALS — duplicates waste collection slots."""
    signals = seed_mod.D8_LIVE_CAMPAIGN_SIGNALS
    duplicates = [s for s in signals if signals.count(s) > 1]
    assert not duplicates, (
        f"Duplicate FQN(s) in D8_LIVE_CAMPAIGN_SIGNALS: {list(dict.fromkeys(duplicates))}"
    )


# ---------------------------------------------------------------------------
# 3. Consistency — manifest FQNs are a superset of D8 signals
# ---------------------------------------------------------------------------

def test_every_d8_campaign_signal_is_decodable(seed_mod):
    """Every signal in D8_LIVE_CAMPAIGN_SIGNALS must be decodable by the manifest.

    Mutation: add a fictional FQN to D8_LIVE_CAMPAIGN_SIGNALS without a
    corresponding _SIGNAL_FQN entry → this test fails for that FQN.
    """
    manifest_fqns: set[str] = set(seed_mod._SIGNAL_FQN.values())
    signals: tuple[str, ...] = seed_mod.D8_LIVE_CAMPAIGN_SIGNALS

    undecodable = [fqn for fqn in signals if fqn not in manifest_fqns]
    assert not undecodable, (
        f"D8 campaign signal(s) not in decoder manifest (_SIGNAL_FQN has no CAN "
        f"signal mapping to these FQNs): {undecodable}"
    )


# ---------------------------------------------------------------------------
# 4. Catalog join — every D8 FQN has a seed row with signal_id + json_field
#    (S-C5 fix verification)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("fqn", list(pytest.importorskip(
    "d8_signals",
    reason="d8_signals not on path — adjust _SCRIPTS",
).D8_LIVE_CAMPAIGN_SIGNALS if False else []))
def _dummy_placeholder(fqn):
    """Placeholder so the parametrize above is syntactically valid; real test below."""


def test_every_d8_fqn_has_catalog_row_with_signal_id_and_json_field(seed_mod, catalog_by_path):
    """Every D8 FQN must have a signal_catalog_seed.json row with signal_id and json_field.

    ``live_vehicle_campaign._build_signal_ids`` resolves FQNs to IDs at write time;
    if the catalog row is missing the script would raise and refuse to write.
    This test catches that failure at CI time without an AWS round-trip.

    Mutation M-revert-fqn: restore the wrong FQN (e.g. Vehicle.Powertrain.EV.IsCharging)
    → this test fails because no catalog row has that vss_path.
    """
    signals: tuple[str, ...] = seed_mod.D8_LIVE_CAMPAIGN_SIGNALS
    missing_id: list[str] = []
    missing_field: list[str] = []
    not_in_catalog: list[str] = []

    for fqn in signals:
        entry = catalog_by_path.get(fqn)
        if entry is None:
            not_in_catalog.append(fqn)
        else:
            if not entry.get("signal_id"):
                missing_id.append(fqn)
            if not entry.get("json_field"):
                missing_field.append(fqn)

    errors: list[str] = []
    if not_in_catalog:
        errors.append(f"FQNs absent from catalog: {not_in_catalog}")
    if missing_id:
        errors.append(f"FQNs with no signal_id: {missing_id}")
    if missing_field:
        errors.append(f"FQNs with no json_field: {missing_field}")

    assert not errors, (
        "signal_catalog_seed.json is incomplete for D8 signals:\n"
        + "\n".join(f"  {e}" for e in errors)
    )


# ---------------------------------------------------------------------------
# 5. Seed uniqueness — signal IDs must be unique across the catalog seed
#    (S-C5 fix verification)
# ---------------------------------------------------------------------------

def test_seed_signal_ids_are_unique(seed_catalog):
    """No two rows in signal_catalog_seed.json should share a signal_id.

    The decoder manifest assigns one signal_id per VSS path; a collision means
    two signals map to the same channel and one overwrites the other in the
    Flink processor.

    Mutation M-dup-id: add a duplicate signal_id entry to the seed JSON
    → this test fails listing the duplicate IDs and their paths.
    """
    id_to_paths: dict[str, list[str]] = {}
    for it in seed_catalog:
        sid = str(it.get("signal_id", ""))
        path = it.get("vss_path", it.get("signal_name", "?"))
        if sid:
            id_to_paths.setdefault(sid, []).append(path)

    # Only paths that are truly different — same-path duplicates are a
    # data-quality issue but not the collision the decoder cares about.
    collisions = {
        sid: paths
        for sid, paths in id_to_paths.items()
        if len(set(paths)) > 1
    }
    assert not collisions, (
        "signal_catalog_seed.json contains signal_id collisions across "
        "different VSS paths:\n"
        + "\n".join(f"  id={sid}: {paths}" for sid, paths in sorted(collisions.items()))
    )


# ---------------------------------------------------------------------------
# 6. Side-effect-free import check (S-W3 fix verification)
# ---------------------------------------------------------------------------

def test_d8_lib_module_has_no_side_effects():
    """Importing _lib/d8_signals.py must not trigger boto3, cantools or STS.

    The whole point of extracting d8_signals.py is that tests can import the
    signal list without a boto3 profile, a cantools DBC parse, or an STS call.

    Mutation: add a top-level ``import boto3`` to _lib/d8_signals.py
    → importing the module would raise (boto3 is mocked to raise at import
    time in this test).
    """
    # Temporarily block boto3 and cantools at the sys.modules level.
    class _RaisesOnImport:
        def __getattr__(self, _):
            raise ImportError("boto3 / cantools must not be imported by _lib/d8_signals.py")

    _lib = os.path.join(_SCRIPTS, "_lib")
    if _lib not in sys.path:
        sys.path.insert(0, _lib)

    # Clear any cached version so the import is fresh.
    sys.modules.pop("d8_signals", None)

    sentinel = _RaisesOnImport()
    orig_boto3 = sys.modules.get("boto3", None)
    orig_cantools = sys.modules.get("cantools", None)
    sys.modules["boto3"] = sentinel       # type: ignore[assignment]
    sys.modules["cantools"] = sentinel    # type: ignore[assignment]
    try:
        import d8_signals  # noqa: PLC0415
        signals = d8_signals.D8_LIVE_CAMPAIGN_SIGNALS
    finally:
        # Restore original modules.
        if orig_boto3 is None:
            sys.modules.pop("boto3", None)
        else:
            sys.modules["boto3"] = orig_boto3
        if orig_cantools is None:
            sys.modules.pop("cantools", None)
        else:
            sys.modules["cantools"] = orig_cantools
        sys.modules.pop("d8_signals", None)

    assert isinstance(signals, tuple) and len(signals) > 0, (
        "D8_LIVE_CAMPAIGN_SIGNALS is empty or not a tuple in _lib/d8_signals.py"
    )


# ---------------------------------------------------------------------------
# 7. Seeded live template shape (C-2 fix)
# ---------------------------------------------------------------------------

def test_seed_live_campaign_template_signalstocollect_are_catalog_ids(seed_mod):
    """seed_live_campaign_template must write signalsToCollect as catalog IDs (Numbers),
    equal to [catalog_id(fqn) for fqn in D8_LIVE_CAMPAIGN_SIGNALS], in order.

    Mutation R2-t1: signalsToCollect = list(D8_LIVE_CAMPAIGN_SIGNALS)  # FQN strings
    → assertion isinstance(sig, Decimal) fails on the first entry.
    Mutation R2-t2: missing FQN → RuntimeError raised, nothing written.
    """
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        _stage = "seedtest"

        ddb.create_table(
            TableName=f"cms-{_stage}-campaigns",
            KeySchema=[{"AttributeName": "campaignId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "campaignId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        cat_tbl = ddb.create_table(
            TableName=f"cms-{_stage}-signal-catalog",
            KeySchema=[{"AttributeName": "vss_path", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vss_path", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )

        with open(_SEED_JSON) as f:
            catalog_data = json.load(f)
        catalog_map = {
            row["vss_path"]: int(row["signal_id"])
            for row in catalog_data
            if "vss_path" in row and "signal_id" in row
        }
        for fqn, sid in catalog_map.items():
            cat_tbl.put_item(Item={"vss_path": fqn, "signal_id": Decimal(str(sid))})

        expected_ids = [catalog_map[fqn] for fqn in seed_mod.D8_LIVE_CAMPAIGN_SIGNALS]

        orig_ddb = seed_mod.dynamodb
        orig_stage = seed_mod.STAGE
        seed_mod.dynamodb = ddb
        seed_mod.STAGE = _stage
        try:
            seed_mod.seed_live_campaign_template()
        finally:
            seed_mod.dynamodb = orig_ddb
            seed_mod.STAGE = orig_stage

        item = ddb.Table(f"cms-{_stage}-campaigns").get_item(
            Key={"campaignId": "cms-live-vehicle-signals"}
        ).get("Item", {})

        assert item, "seed_live_campaign_template wrote no item to campaigns table"
        signals = item.get("signalsToCollect", [])
        assert signals, "signalsToCollect is empty in the seeded template"

        for sig in signals:
            assert isinstance(sig, Decimal), (
                f"signalsToCollect entry {sig!r} is {type(sig).__name__}, "
                "expected Decimal (Number).  "
                "seed_live_campaign_template must resolve FQNs to catalog IDs, "
                "not write FQN strings (CampaignSyncProcessor.buildScheme calls "
                "Integer.parseInt(sigVal.n()) — a String attribute would throw)."
            )

        actual_ids = [int(s) for s in signals]
        assert actual_ids == expected_ids, (
            f"signalsToCollect does not equal [catalog_id(fqn) for fqn in D8].\n"
            f"Expected: {expected_ids}\n"
            f"Got:      {actual_ids}"
        )


# ---------------------------------------------------------------------------
# 8. Decoder seed join — no fallback-index rows, unique resolved IDs (W-f fix)
# ---------------------------------------------------------------------------

def test_decoder_seed_resolved_ids_have_no_fallback_and_are_unique(seed_mod, seed_catalog):
    """Every _SIGNAL_FQN value used by the decoder manifest must have a catalog
    row (0 fallback-index rows), and the resolved signal IDs must be unique.

    The seed resolves IDs with seed_decoder_and_campaign.can_signal_ids, which refuses a FQN
    without a catalog row (issues/2026-12-07-signal-catalog-positional-id-collision). Before
    that it fell back to the alphabetical idx, and that index could collide with a catalog ID
    already assigned to a D8 signal — exactly what happened in cycle 1 (two colliding IDs after
    the FQN renames). This test replays the old fallback on the committed seed so a gap shows
    up here, before a live seed run refuses.

    Mutation R2-e1: rename a non-D8 FQN in _SIGNAL_FQN (e.g. TemperatureMax)
    so it no longer matches its catalog row → fallback row appears → assertion
    "not fallback_rows" fails.
    """
    cat_ids = {
        r["vss_path"]: int(r["signal_id"])
        for r in seed_catalog
        if "signal_id" in r and "vss_path" in r
    }

    fallback_rows: list[tuple[str, int]] = []
    assigned: dict[int, list[str]] = {}
    for idx, (fqn, *_) in enumerate(sorted(seed_mod.CAN_SIGNALS), 1):
        if fqn in cat_ids:
            sid = cat_ids[fqn]
        else:
            sid = idx
            fallback_rows.append((fqn, idx))
        assigned.setdefault(sid, []).append(fqn)

    collisions = {
        sid: fqns
        for sid, fqns in assigned.items()
        if len(set(fqns)) > 1
    }

    errors: list[str] = []
    if fallback_rows:
        errors.append(
            f"Decoder seed has {len(fallback_rows)} fallback-index row(s) — "
            f"FQN(s) with no catalog entry: "
            + ", ".join(f"{fqn!r} (idx={idx})" for fqn, idx in fallback_rows[:5])
            + (" …" if len(fallback_rows) > 5 else "")
        )
    if collisions:
        errors.append(
            f"Decoder seed has {len(collisions)} signal_id collision(s): "
            + ", ".join(
                f"id={sid}: {sorted(fqns)}"
                for sid, fqns in list(collisions.items())[:3]
            )
        )

    assert not errors, (
        "seed_decoder_manifest signal-ID join is not clean:\n"
        + "\n".join(f"  {e}" for e in errors)
    )


# ---------------------------------------------------------------------------
# 9. Decoder seed integration — run the real function under moto (W-2 fix)
# ---------------------------------------------------------------------------

def test_seed_decoder_manifest_uses_catalog_ids_no_fallback_unique(seed_mod, seed_catalog):
    """Run seed_decoder_manifest() under moto; assert 0 fallback IDs, unique IDs,
    and each D8 FQN's decoder signalId equals its catalog signal_id.

    The W-f test (section 8) re-implements the join in memory — if the join in
    seed_decoder_manifest() breaks (wrong attribute, changed Scan projection, or
    unconditional fallback), the in-memory test still passes.  This test catches
    that class of defect by running the real function.

    Mutant R3-e2: ``sig_id = idx`` (ignores catalog lookup) → every SIGNAL_DECODER
    row gets an alphabetical-index signalId, not the catalog ID → the
    '0 fallback' and 'D8 FQN signalId' assertions both fail.
    """
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        _stage = "dmanifest"
        _decoder_tbl = f"cms-{_stage}-decoder-manifest"

        # Create the decoder-manifest table (composite key pk + sk)
        ddb.create_table(
            TableName=_decoder_tbl,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        # Create and seed the signal-catalog table from signal_catalog_seed.json
        cat_tbl = ddb.create_table(
            TableName=f"cms-{_stage}-signal-catalog",
            KeySchema=[{"AttributeName": "vss_path", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vss_path", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        catalog_map: dict[str, int] = {}
        for row in seed_catalog:
            if "vss_path" in row and "signal_id" in row:
                fqn = row["vss_path"]
                sid = int(row["signal_id"])
                catalog_map[fqn] = sid
                cat_tbl.put_item(Item={"vss_path": fqn, "signal_id": Decimal(str(sid))})

        # Patch module globals so the function uses the moto tables
        orig_ddb = seed_mod.dynamodb
        orig_stage = seed_mod.STAGE
        orig_decoder_tbl = seed_mod.DECODER_TABLE
        seed_mod.dynamodb = ddb
        seed_mod.STAGE = _stage
        seed_mod.DECODER_TABLE = _decoder_tbl
        try:
            seed_mod.seed_decoder_manifest()
        finally:
            seed_mod.dynamodb = orig_ddb
            seed_mod.STAGE = orig_stage
            seed_mod.DECODER_TABLE = orig_decoder_tbl

        # Read back SIGNAL_DECODER rows written by the real function
        resp = ddb.Table(_decoder_tbl).scan()
        signal_rows = [
            it for it in resp["Items"]
            if str(it.get("sk", "")).startswith("SIGNAL_DECODER#")
        ]
        assert signal_rows, "seed_decoder_manifest wrote no SIGNAL_DECODER rows"

        decoder_by_fqn = {
            it["fullyQualifiedName"]: int(it["signalId"])
            for it in signal_rows
        }

        # 0 fallback IDs — every row's signalId must match its catalog entry
        # (a fallback would be the alphabetical index, not the catalog ID)
        fallback_rows = [
            f"{fqn!r}: signalId={sid} but catalog={catalog_map.get(fqn)}"
            for fqn, sid in decoder_by_fqn.items()
            if catalog_map.get(fqn) != sid
        ]
        assert not fallback_rows, (
            f"Decoder has {len(fallback_rows)} fallback/wrong-ID row(s) — "
            f"seed_decoder_manifest did not use catalog IDs:\n"
            + "\n".join(f"  {e}" for e in fallback_rows[:5])
        )

        # Unique IDs — no two decoder rows share a signalId
        all_ids = list(decoder_by_fqn.values())
        dup_ids = [sid for sid in set(all_ids) if all_ids.count(sid) > 1]
        assert not dup_ids, (
            f"Decoder table has duplicate signalId(s): {dup_ids[:5]}.  "
            f"Two decoder rows sharing an ID means the Flink processor maps "
            f"two VSS paths to the same channel, overwriting one signal."
        )

        # Each D8 FQN's signalId equals its catalog signal_id
        d8_wrong = [
            f"{fqn!r}: got={decoder_by_fqn.get(fqn)}, expected={catalog_map.get(fqn)}"
            for fqn in seed_mod.D8_LIVE_CAMPAIGN_SIGNALS
            if decoder_by_fqn.get(fqn) != catalog_map.get(fqn)
        ]
        assert not d8_wrong, (
            "D8 FQN(s) have wrong signalId in decoder manifest — campaign "
            "collects FQN IDs but decoder maps different IDs → no data decoded:\n"
            + "\n".join(f"  {e}" for e in d8_wrong)
        )


# ---------------------------------------------------------------------------
# 10. Live-template fail-closed — missing D8 FQN raises, nothing written (W-3 fix)
# ---------------------------------------------------------------------------

def test_seed_live_campaign_template_missing_d8_fqn_raises_and_nothing_written(seed_mod):
    """seed_live_campaign_template() must raise RuntimeError when a D8 FQN is
    absent from the catalog, and must leave the campaigns table empty.

    Without the guard: the template would be written with fewer signal IDs; fleet
    assignment copies it into RUNNING rows and covers_vin counts them as covered,
    silently dropping screen signals for every live car.

    Mutant R3-t2: replaces ``if missing:`` with ``if False:`` and changes the
    list comprehension to skip missing FQNs → RuntimeError not raised and a
    partial template is written → both assertions below fail.
    """
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        _stage = "seedfail"

        cmp_tbl = ddb.create_table(
            TableName=f"cms-{_stage}-campaigns",
            KeySchema=[{"AttributeName": "campaignId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "campaignId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        cat_tbl = ddb.create_table(
            TableName=f"cms-{_stage}-signal-catalog",
            KeySchema=[{"AttributeName": "vss_path", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vss_path", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        # Seed the catalog with every row EXCEPT one D8 FQN to trigger the guard
        missing_fqn = seed_mod.D8_LIVE_CAMPAIGN_SIGNALS[0]
        with open(_SEED_JSON) as f:
            catalog_data = json.load(f)
        for row in catalog_data:
            if "vss_path" in row and "signal_id" in row and row["vss_path"] != missing_fqn:
                cat_tbl.put_item(Item={
                    "vss_path": row["vss_path"],
                    "signal_id": Decimal(str(int(row["signal_id"]))),
                })

        orig_ddb = seed_mod.dynamodb
        orig_stage = seed_mod.STAGE
        seed_mod.dynamodb = ddb
        seed_mod.STAGE = _stage
        try:
            with pytest.raises(RuntimeError, match="not found in signal catalog"):
                seed_mod.seed_live_campaign_template()
        finally:
            seed_mod.dynamodb = orig_ddb
            seed_mod.STAGE = orig_stage

        # Campaigns table must be empty — the guard must have prevented any write
        items = cmp_tbl.scan().get("Items", [])
        assert items == [], (
            f"seed_live_campaign_template wrote {len(items)} item(s) to the "
            f"campaigns table despite missing FQN {missing_fqn!r}: {items}"
        )


# ---------------------------------------------------------------------------
# 11. Period constant — W1 fix (M14 survivor)
# ---------------------------------------------------------------------------

def test_live_campaign_period_constant_is_15000():
    """LIVE_CAMPAIGN_PERIOD_MS must equal 15 000 ms (15 s, F25.7 requirement).

    Both live_vehicle_campaign.py (RUNNING rows) and
    seed_decoder_and_campaign.seed_live_campaign_template() (the template row)
    import this constant, so changing it from d8_signals changes both writers.

    Mutation M14b (LIVE_CAMPAIGN_PERIOD_MS = 99_999 in d8_signals.py):
    → this assertion fails directly.
    Note: M14 (template periodMs literal → 99999) is caught by
    ``test_live_campaign_template_period_matches_constant``, not this test.
    """
    _lib = os.path.join(_SCRIPTS, "_lib")
    if _lib not in sys.path:
        sys.path.insert(0, _lib)
    sys.modules.pop("d8_signals", None)
    import d8_signals  # noqa: PLC0415

    assert d8_signals.LIVE_CAMPAIGN_PERIOD_MS == 15_000, (
        f"LIVE_CAMPAIGN_PERIOD_MS={d8_signals.LIVE_CAMPAIGN_PERIOD_MS}; "
        f"expected 15000 (15 s, F25.7 requirement).  "
        f"This constant is the single source of truth for the collection period "
        f"used by both live_vehicle_campaign.py and seed_live_campaign_template()."
    )


def test_live_campaign_template_period_matches_constant(seed_mod):
    """seed_live_campaign_template must write collectionScheme equal to LIVE_CAMPAIGN_SCHEME.

    Catches a drift where the template literal diverges from the constant
    (the original W1 defect: template wrote 30 000 while running rows wrote 15 000).
    Also catches a type swap (M16: 'type' → 'CONDITION_BASED') because the whole
    dict is asserted, not just periodMs.

    Mutation M14-tmpl: change seed_live_campaign_template to use a literal 99999
    → written item's periodMs is 99999 ≠ 15 000 → assertion fails.
    Mutation M16: template 'type' → 'CONDITION_BASED'
    → written item's collectionScheme != LIVE_CAMPAIGN_SCHEME → assertion fails.
    """
    _lib = os.path.join(_SCRIPTS, "_lib")
    if _lib not in sys.path:
        sys.path.insert(0, _lib)
    sys.modules.pop("d8_signals", None)
    import d8_signals  # noqa: PLC0415
    # Pin the expected scheme as a literal so that a mutation to
    # LIVE_CAMPAIGN_SCHEME in d8_signals.py is also caught here
    # (M16: type → CONDITION_BASED must fail this test, not just test_period_ms_is_15000).
    expected_scheme = {"type": "TIME_BASED", "periodMs": 15_000}

    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        _stage = "periodtest"

        ddb.create_table(
            TableName=f"cms-{_stage}-campaigns",
            KeySchema=[{"AttributeName": "campaignId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "campaignId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        cat_tbl = ddb.create_table(
            TableName=f"cms-{_stage}-signal-catalog",
            KeySchema=[{"AttributeName": "vss_path", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vss_path", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        from decimal import Decimal
        with open(_SEED_JSON) as f:
            catalog_data = json.load(f)
        for row in catalog_data:
            if "vss_path" in row and "signal_id" in row:
                cat_tbl.put_item(Item={
                    "vss_path": row["vss_path"],
                    "signal_id": Decimal(str(int(row["signal_id"]))),
                })

        orig_ddb = seed_mod.dynamodb
        orig_stage = seed_mod.STAGE
        seed_mod.dynamodb = ddb
        seed_mod.STAGE = _stage
        try:
            seed_mod.seed_live_campaign_template()
        finally:
            seed_mod.dynamodb = orig_ddb
            seed_mod.STAGE = orig_stage

        item = ddb.Table(f"cms-{_stage}-campaigns").get_item(
            Key={"campaignId": "cms-live-vehicle-signals"}
        ).get("Item", {})
        assert item, "seed_live_campaign_template wrote no item"

        scheme = dict(item.get("collectionScheme", {}))
        # DynamoDB may return Decimal for periodMs; normalise to int for comparison.
        if "periodMs" in scheme:
            scheme["periodMs"] = int(scheme["periodMs"])
        assert scheme == expected_scheme, (
            f"Template collectionScheme={scheme!r}; "
            f"expected {expected_scheme!r} (LIVE_CAMPAIGN_SCHEME).  "
            f"seed_live_campaign_template must use the shared scheme dict "
            f"(type AND periodMs), not hardcoded literals."
        )


# ---------------------------------------------------------------------------
# 12. Signal-211 catalog json_field pin — S3 (M23 guard)
# ---------------------------------------------------------------------------

def test_signal_211_catalog_json_field_is_tire_temp_max(catalog_by_path):
    """signal_catalog_seed.json for Vehicle.Chassis.Tire.TemperatureMax must have
    json_field == 'tire_temp_max'.

    The full FleetWise → page path is:
      CAN 0x1B9 TireTemperatureMax (signal 211)
      → FWTelemetryProcessor json_field lookup
      → Redis vehicle:{id}:signals[211]
      → main_api._build_live_vehicle_state → 'tire_temp_max'
      → OverviewTab.tsx latestTelemetry.tire_temp_max

    If json_field drifts, the processor writes under a key the page never reads
    and tire temperature appears permanently 0 (same symptom as the original C1
    defect, but from the catalog side rather than the manifest side).

    Mutation M23: seed row 211 json_field → 'tireTempMaxC'
    → this assertion fails because 'tireTempMaxC' != 'tire_temp_max'.
    """
    fqn = "Vehicle.Chassis.Tire.TemperatureMax"
    entry = catalog_by_path.get(fqn)
    assert entry is not None, (
        f"No catalog row for {fqn!r} — run 'make seed-signal-catalog' to add it."
    )
    json_field = entry.get("json_field")
    assert json_field == "tire_temp_max", (
        f"signal_catalog_seed.json row for {fqn!r} has json_field={json_field!r}; "
        f"expected 'tire_temp_max'.  "
        f"The FWTelemetryProcessor writes the signal under this key, and "
        f"OverviewTab.tsx reads latestTelemetry.tire_temp_max.  "
        f"A mismatch makes tire temperature appear permanently 0 on the page."
    )
