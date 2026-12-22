# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Parity test for the retire CMS-FLEET-MODEL spec (T2.1 D4).

Reads the staging fixture captured at T1.3 (read-only):
  deployment/scripts/tests/fixtures/retire_meridian_rows_2026-12-09.json

For each Meridian model, verifies that:
  1. signal_set(model, fx["catalog"], candidate_rows(catalog_ids(fx["catalog"])), config)
     produces the same set of sks as the fixture.
  2. The sha256 of the full rows (after _copy_row) equals the fixture's rows_sha256.
  3. candidate_rows(catalog_ids(fx["catalog"])) == fx["baseline_rows"]
     (no Meridian manifest's content changes).

The capture predates VSS 6.1 D1.2, which adds the default OBD block's 228 rows beyond stage 4's ten (spec D9). The
fixture's catalog gets those rows' catalog IDs (from the block, as seed_edge_interface_signals writes them); each
comparison then requires the extra rows to be exactly the block's new rows (per model: the ones its powertrain keeps)
and everything else to equal the capture.

Run:  cd deployment && python3 -m pytest scripts/tests/test_retire_model_rows_parity.py -q
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import sys
from decimal import Decimal

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
_LIB = os.path.join(_SCRIPTS, "_lib")
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
for _p in (_SCRIPTS, _LIB, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import decoder_rows  # noqa: E402
import obd_block  # noqa: E402
from fwe_model_manifest_content import load_config, signal_set  # noqa: E402
from seed_meridian_decoder_manifests import _copy_row  # noqa: E402

_FIXTURE = os.path.join(_HERE, "fixtures", "retire_meridian_rows_2026-12-09.json")


# ---------------------------------------------------------------------------
# Helpers — copied from live-check/capture_parity_fixture.py as the brief requires.
# ---------------------------------------------------------------------------

def plain(v):
    """Normalise Decimal (from DynamoDB) to Python native types."""
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, dict):
        return {k: plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [plain(x) for x in v]
    return v


def rows_sha256(rows: list) -> str:
    """SHA256 over the full rows list, sorted by sk, with sort_keys=True."""
    canon = json.dumps(
        sorted((plain(r) for r in rows), key=lambda r: r["sk"]),
        sort_keys=True,
    )
    return hashlib.sha256(canon.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def raw_fx():
    """The capture as recorded (pre-rename, 2026-12-09). Only used to check the recorded hashes."""
    with open(_FIXTURE) as fh:
        return json.load(fh)


@pytest.fixture(scope="module")
def fx(raw_fx):
    """The capture moved to VSS 6.1 and D10's merges (what the writers produce since T3.9).

    The catalog goes through ``merge_catalog_rows`` (a retired ID's rows take the canonical's ID) and the baseline
    rows through ``merge_capture_rows`` (a retired ID's row dropped, ``decoder_from`` swapped). Each model's sks are
    derived the same way: ``merge_capture_rows`` over the model's captured rows.
    """
    from _lib.vss_paths import merge_capture_rows, merge_catalog_rows  # noqa: PLC0415
    raw_rows = raw_fx["baseline_rows"]
    models = {}
    for name, entry in raw_fx["models"].items():
        raw_sks = set(entry["sks"])
        # a model's retired rows without their canonical are dropped (signal_set by primary group), as --apply's
        # plan_decoder drops them (review g3d2 S2, F3)
        sks = sorted(r["sk"] for r in merge_capture_rows([r for r in raw_rows if r["sk"] in raw_sks]))
        models[name] = dict(entry, sks=sks, count=len(sks))
    # VSS 6.1 T3.10 (D11): a CAN row whose ID has a conversion entry carries the converted factor/offset since 3D.4.
    baseline_rows = [_converted(r) for r in merge_capture_rows(raw_rows)]
    return dict(raw_fx, catalog=merge_catalog_rows(raw_fx["catalog"]), baseline_rows=baseline_rows, models=models)


def _converted(row: dict) -> dict:
    """``row`` with conversions-6.1.json applied to its CAN payload when its signal ID has an entry (T3.10)."""
    conv = decoder_rows.load_conversions().get(plain(row.get("signalId")))
    if conv is None or row.get("signalDecoderType") != "CAN_SIGNAL_DECODER":
        return row
    params = decoder_rows._decode(row)
    params["factor"], params["offset"] = decoder_rows.converted_scaling(params["factor"], params["offset"], *conv)
    return {**row, "signalDecoderPayload": decoder_rows._encode(params)}


def _model_rows(capture: dict, entry: dict) -> list:
    """The model's partition rows as the seed copies them: the capture's baseline rows with the model's sks."""
    ref = entry["ref"]
    sks = set(entry["sks"])
    return [_copy_row(r, f"DECODER#{ref}#1", ref) for r in capture["baseline_rows"] if r["sk"] in sks]


def test_recorded_hashes_match_the_unrenamed_capture(raw_fx):
    """The recorded rows_sha256 hashes pre-rename rows; they must still hash the un-renamed capture (no drift)."""
    bad = [name for name, entry in raw_fx["models"].items()
           if rows_sha256(_model_rows(raw_fx, entry)) != entry["rows_sha256"]]
    assert not bad, f"capture drifted from its recorded rows_sha256: {bad}"


@pytest.fixture(scope="module")
def config():
    return load_config()


_BLOCK = obd_block.load_block()
#: D1.2's rows: block signals the 2026-12-09 capture predates (stage 4's ten are in it).
_D12_SIGNALS = [s for s in _BLOCK["signals"] if s["signalId"] not in obd_block.STAGE4_ROWS]
_D12_SKS = {"SIGNAL_DECODER#" + s["fullyQualifiedName"] for s in _D12_SIGNALS}
# VSS 6.1 T3.11 (3D.3a): 1406's time gap gained a DBC signal (frame 321 FollowingTimeGap) after the capture; its row
# is pinned by test_decoder_rows.test_1406_decodes_the_time_gap_signal and left out of the capture comparisons.
_T311_FQN = "Vehicle.ADAS.ObstacleDetection.Front.Center.TimeGap"
_T311_SK = "SIGNAL_DECODER#" + _T311_FQN
# Critical events stage 2 D10 (T6.1): crash input 1407 (frame 459 CrashDetected) came after the capture too; kept on
# every model by alwaysKeep (pinned by test_fwe_model_manifest_content.test_every_model_keeps_crash_1407) and left
# out of the capture comparisons.
_T61_FQN = "Vehicle.CMS.Safety.CrashDetected"
_T61_SK = "SIGNAL_DECODER#" + _T61_FQN
# Fix group B2: wheel vibration 1401 (frame 460 WheelVibration), after the capture as well. It is kept by its catalog
# group "Chassis" (in every profile; pinned by test_fwe_model_manifest_content.test_every_model_keeps_wheel_vibration_1401),
# not by alwaysKeep, and the capture's catalog has no 1401 row, so the kept-set check adds the checked-in seed's row.
_B2_FQN = "Vehicle.CMS.Chassis.WheelVibration"
_B2_SK = "SIGNAL_DECODER#" + _B2_FQN
with open(os.path.join(_SCRIPTS, "signal_catalog_seed.json")) as _fh:
    _B2_CATALOG_ROWS = [r for r in json.load(_fh) if str(r.get("signal_id")) == "1401"]
_POST_CAPTURE_SKS = {_T311_SK, _T61_SK, _B2_SK}


def _d12_sks_for(powertrain):
    return {"SIGNAL_DECODER#" + s["fullyQualifiedName"] for s in _D12_SIGNALS if powertrain in s["powertrains"]}


@pytest.fixture(scope="module")
def candidate_rows_from_fixture(fx):
    """candidate_rows built from the fixture's catalog (not from DynamoDB), plus D1.2's OBD catalog IDs."""
    ids = decoder_rows.catalog_ids(fx["catalog"])
    assert not {s["fullyQualifiedName"] for s in _D12_SIGNALS} & set(ids), "capture already has D1.2 rows"
    ids.update({s["fullyQualifiedName"]: s["signalId"] for s in _D12_SIGNALS})
    assert _T311_FQN not in ids, "capture already has 1406's time gap"
    ids[_T311_FQN] = 1406
    assert _T61_FQN not in ids, "capture already has crash 1407"
    ids[_T61_FQN] = 1407
    assert _B2_FQN not in ids, "capture already has wheel vibration 1401"
    ids[_B2_FQN] = 1401
    return decoder_rows.candidate_rows(ids)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestParityPerModel:
    """For each Meridian model, signal_set produces the same sks and sha256
    as the staging partition captured at T1.3.

    Mutant: one model's kept set loses a row (parity test catches it).
    """

    def _model_params(fx, config):
        """Parametrize over (model_name, fixture entry)."""
        return [
            pytest.param(name, entry, id=name)
            for name, entry in fx.get("models", {}).items()
        ]

    @pytest.mark.parametrize("model_name,fx_entry", _model_params.__func__.__defaults__[0]  # filled below
                             if False else [])
    def test_sks_and_sha256_placeholder(self, model_name, fx_entry, candidate_rows_from_fixture, config, fx):
        pass  # replaced by the real parametrized test below


#: The Azimuth went HYBRID -> EV in the yaml (critical events stage 2 T5.1) after this fixture was captured. Its built
#: set is the 2026-12-09 partition minus exactly these 16 rows (T1.6 plan § 2) until the manifest change lands on
#: staging; anything else missing, or anything extra, still fails.
_AZIMUTH_EV_DROPS = {
    f"SIGNAL_DECODER#{n}" for n in (
        "Vehicle.OBD.CoolantTemperature", "Vehicle.OBD.EngineLoad", "Vehicle.OBD.EngineSpeed",
        "Vehicle.OBD.FuelLevel", "Vehicle.OBD.IntakeTemp", "Vehicle.OBD.ThrottlePosition",
        # VSS 6.1 names (renames-6.1.json), as the renamed capture's sks carry them.
        "Vehicle.CMS.Powertrain.CombustionEngine.CatalystTemperature",
        "Vehicle.CMS.Powertrain.CombustionEngine.ExhaustGasTemperature",
        "Vehicle.CMS.Powertrain.CombustionEngine.IntakeAirTemperature",
        "Vehicle.Powertrain.CombustionEngine.TPS",
        "Vehicle.CMS.Powertrain.CombustionEngine.TurboBoostPressure",
        "Vehicle.CMS.Powertrain.FuelSystem.FuelType", "Vehicle.CMS.Powertrain.FuelSystem.Pressure",
        "Vehicle.CMS.Powertrain.RemoteStart.IsActive", "Vehicle.Powertrain.Transmission.CurrentGear",
        "Vehicle.Powertrain.Transmission.Temperature",
    )
}


def test_parity_all_models(fx, config, candidate_rows_from_fixture):
    """Single test that checks all 7 Meridian models in one pass.

    Mutant: one model's kept set loses a row → sha256 mismatch or sks mismatch → fails.
    The Azimuth is compared against the fixture minus ``_AZIMUTH_EV_DROPS`` (sks only: the fixture's sha256 covers
    the old set).
    """
    failures = []
    for model_name, entry in fx["models"].items():
        ref = entry["ref"]
        fixture_sks = sorted(entry["sks"])
        # The recorded hash is over pre-rename rows; hash the renamed capture's rows for this model the same way.
        fixture_sha256 = rows_sha256(_model_rows(fx, entry))

        assert not [r for r in fx["catalog"] if str(r.get("signal_id")) == "1401"], "capture already has 1401"
        kept, _ = signal_set(
            model_name,
            fx["catalog"] + _B2_CATALOG_ROWS,
            candidate_rows_from_fixture,
            config,
        )

        # Build the full rows (with pk and decoderManifestName) as the seed would.
        target_pk = f"DECODER#{ref}#1"
        rows = [_copy_row(r, target_pk, ref) for r in kept]

        d12 = {r["sk"] for r in rows} & _D12_SKS
        if d12 != _d12_sks_for(config["models"][model_name]["powertrain"]):
            failures.append(f"{model_name}: D1.2 OBD rows are not the block's for its powertrain")
        if _T61_SK not in {r["sk"] for r in rows}:
            failures.append(f"{model_name}: crash 1407 not kept")
        if _B2_SK not in {r["sk"] for r in rows}:
            failures.append(f"{model_name}: wheel vibration 1401 not kept")
        rows = [r for r in rows if r["sk"] not in _D12_SKS and r["sk"] not in _POST_CAPTURE_SKS]
        got_sks = sorted(r["sk"] for r in rows)
        got_sha256 = rows_sha256(rows)

        if model_name == "MERIDIAN-AZIMUTH":
            assert _AZIMUTH_EV_DROPS <= set(fixture_sks), "fixture lacks an Azimuth EV drop"
            expected = sorted(set(fixture_sks) - _AZIMUTH_EV_DROPS)
            if got_sks != expected:
                failures.append(
                    f"{model_name}: sks mismatch vs fixture minus the 16 EV drops\n"
                    f"  missing: {sorted(set(expected) - set(got_sks))}\n"
                    f"  extra:   {sorted(set(got_sks) - set(expected))}"
                )
            continue

        if got_sks != fixture_sks:
            failures.append(
                f"{model_name}: sks mismatch\n"
                f"  missing: {sorted(set(fixture_sks) - set(got_sks))}\n"
                f"  extra:   {sorted(set(got_sks) - set(fixture_sks))}"
            )
        elif got_sha256 != fixture_sha256:
            failures.append(
                f"{model_name}: rows sha256 mismatch\n"
                f"  got:      {got_sha256}\n"
                f"  expected: {fixture_sha256}"
            )

    assert not failures, (
        f"Parity check failed for {len(failures)} model(s):\n"
        + "\n".join(failures)
    )


def test_candidate_rows_equal_baseline_rows(fx, candidate_rows_from_fixture):
    """candidate_rows(catalog_ids(fx.catalog)) == fx.baseline_rows.

    Proves that the in-memory row builder produces the same rows as the staging
    baseline partition (DECODER#cms-fleet-v3#1) that was captured at T1.3.
    No Meridian manifest's content changes (spec D4 parity rule).

    Mutant: one model's kept set loses a row (this would show up as a sha256
    mismatch in test_parity_all_models; this test checks the source).
    """
    # The fixture baseline_rows have no pk/decoderManifestName (stripped at capture).
    fixture_rows = fx["baseline_rows"]

    # candidate_rows also has no pk/decoderManifestName.
    # Sort both by sk for comparison.
    assert {r["sk"] for r in candidate_rows_from_fixture} & _D12_SKS == _D12_SKS
    assert _POST_CAPTURE_SKS <= {r["sk"] for r in candidate_rows_from_fixture}
    got = sorted((plain(r) for r in candidate_rows_from_fixture
                  if r["sk"] not in _D12_SKS and r["sk"] not in _POST_CAPTURE_SKS),
                 key=lambda r: r["sk"])
    want = sorted((plain(r) for r in fixture_rows), key=lambda r: r["sk"])

    assert got == want, (
        f"candidate_rows != fixture baseline_rows:\n"
        f"  got  {len(got)} rows\n"
        f"  want {len(want)} rows\n"
        + (
            f"  first mismatch at index {next(i for i, (a, b) in enumerate(zip(got, want)) if a != b)}"
            if len(got) == len(want) else ""
        )
    )


def _wire(row: dict, pk: str) -> dict:
    out = {"pk": {"S": pk}}
    for k, v in row.items():
        out[k] = {"N": str(v)} if isinstance(v, int) else {"S": v}
    return out


def test_plan_decoder_matches_merge_capture_rows_per_meridian_model(raw_fx):
    """Review g3d2 F3: vss_rename.plan_decoder over each Meridian model partition as captured (pre-rename wire
    items, the shipped renames and decoder_from) refuses nothing, and the partition it leaves has the sks and IDs
    merge_capture_rows gives that model. At least one model holds retired items of a canonical it lacks (the EV
    models' 53/260 of 250), so the rule is exercised. Mutant: a lone retired item renumbered -> fails."""
    import vss_rename  # noqa: PLC0415
    from _lib.vss_paths import load_renames_by_id, load_retired_ids, merge_capture_rows  # noqa: PLC0415

    by_id = load_renames_by_id()
    decoder_from = vss_rename._load_decoder_from()
    retired = {int(k): int(v) for k, v in load_retired_ids().items()}
    exercised = []
    failures = []
    for name, entry in sorted(raw_fx["models"].items()):
        ref = entry["ref"]
        pk = f"DECODER#{ref}#1"
        sks = set(entry["sks"])
        rows = [r for r in raw_fx["baseline_rows"] if r["sk"] in sks]
        ids = {int(r["signalId"]) for r in rows}
        if any(c not in ids for s, c in retired.items() if s in ids):
            exercised.append(name)
        raw = [_wire(r, pk) for r in rows]
        plan = vss_rename.plan_decoder(raw, {ref}, by_id, decoder_from, lambda p: p.split("#", 2)[1])
        if plan["refusals"]:
            failures.append(f"{name}: refused: {plan['refusals']}")
            continue
        gone = {d["sk"] for d in plan["deleted"]}
        final = {it["sk"]["S"]: int(it["signalId"]["N"]) for it in raw if it["sk"]["S"] not in gone}
        final.update({w["sk"]: int(w["wire"]["signalId"]["N"]) for w in plan["written"]})
        want = {r["sk"]: int(r["signalId"]) for r in merge_capture_rows(rows)}
        if final != want:
            failures.append(f"{name}: plan_decoder leaves {sorted(set(final.items()) ^ set(want.items()))} "
                            f"different from merge_capture_rows")
    assert exercised, "no Meridian model holds a retired item without its canonical"
    assert not failures, "\n".join(failures)
