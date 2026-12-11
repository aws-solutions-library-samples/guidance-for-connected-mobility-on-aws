# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for fwe_model_manifest_content.

Spec: .kiro/specs/2026-12-01-fwe-per-model-manifests § D4 / T2.1

Run (unit):  cd deployment/scripts && python3 -m pytest -q -p no:cacheprovider tests/test_fwe_model_manifest_content.py
Run (live):  LIVE_TESTS=1 ... (do not run manually; architect gates this)
"""
from __future__ import annotations

import os
import sys
import io
import textwrap
import tempfile

import pytest

_REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..")
)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from deployment.scripts.fwe_model_manifest_content import load_config, signal_set

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
SKIP_LIVE = pytest.mark.skipif(
    not os.getenv("LIVE_TESTS"),
    reason="Set LIVE_TESTS=1 to run against staging",
)

_CONFIG_YAML = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "config", "fwe_model_manifests.yaml")
)

# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------

def _row(signal_id: int, name: str) -> dict:
    """Make a minimal SIGNAL_DECODER# baseline row."""
    return {
        "pk": "DECODER#cms-fleet-v3#1",
        "sk": f"SIGNAL_DECODER#{name}",
        "signalId": str(signal_id),
        "signalDecoderType": "CAN_SIGNAL_DECODER",
        "decoderManifestName": "cms-fleet-v3",
        "fullyQualifiedName": name,
    }


def _custom_row(signal_id: int, name: str) -> dict:
    """CUSTOM_DECODING_SIGNAL row (also a SIGNAL_DECODER# row)."""
    r = _row(signal_id, name)
    r["signalDecoderType"] = "CUSTOM_DECODING_SIGNAL"
    return r


# ~12 signals spanning groups.
#  ID   name (abbreviated)             group
#  1    ADAS.ABS.Active                adas       — in both EV and ICE
#  64   Powertrain.Transmission.Temp   powertrain — ICE/HYBRID only; EV drops
#  282  Powertrain.Transmission.Mode   powertrain — EV override keepSignals:[282]
#  45   Powertrain.Battery.Voltage     ev_specific — EV group; ICE override keepSignals:[45]
#  305  Engine.MisfireCount            powertrain — alwaysKeep 300-324 (EV would drop by group)
#  100  Battery.ChargingState          ev_charging — EV/HYBRID keep; ICE drops
#  200  Speed                          driving     — in both
#  999  ADAS.TCS.Active                adas       — will be in dropSignals
#  300  Safety.AirbagStatus            safety      — alwaysKeep 300-324
#   50  Battery.EVRange                EV Charging — mixed-case; normalise→ev_charging (EV keep)
#   77  Exterior.Light.HighBeam        lighting    — in both
#   88  NoCatalogEntry                 (absent)    — drops "no catalog signal_group"
#  324  MultiRisingEdgeTrigger         (custom)    — CUSTOM_DECODING_SIGNAL, alwaysKeep

BASELINE_ROWS = [
    # Header row — not a SIGNAL_DECODER# row; must be ignored
    {"pk": "DECODER#cms-fleet-v3#1", "sk": "CURRENT_BUILD", "syncId": "test@abc"},
    _row(1,   "Vehicle.ADAS.ABS.Active"),
    _row(64,  "Vehicle.Powertrain.Transmission.Temp"),
    _row(282, "Vehicle.Powertrain.Transmission.DriveMode"),
    _row(45,  "Vehicle.Powertrain.Battery.Voltage"),
    _row(305, "Vehicle.Powertrain.Engine.MisfireCount"),
    _row(100, "Vehicle.Powertrain.Battery.ChargingState"),
    _row(200, "Vehicle.Speed"),
    _row(999, "Vehicle.ADAS.TCS.Active"),
    _row(300, "Vehicle.Safety.AirbagStatus"),
    _row(50,  "Vehicle.Powertrain.Battery.EVRange"),
    _row(77,  "Vehicle.Exterior.Light.HighBeam"),
    _row(88,  "Vehicle.NoCatalogEntry"),
    _custom_row(324, "Vehicle.MultiRisingEdgeTrigger"),
]

CATALOG = [
    # Normal items with signal_id
    {"signal_id": "1",   "signal_group": "adas",        "signal_name": "ABSActive"},
    {"signal_id": "64",  "signal_group": "powertrain",  "signal_name": "TransmissionTemp"},
    {"signal_id": "282", "signal_group": "powertrain",  "signal_name": "TransmissionMode"},
    {"signal_id": "45",  "signal_group": "ev_specific", "signal_name": "BatteryVoltage"},
    {"signal_id": "305", "signal_group": "powertrain",  "signal_name": "MisfireCount"},
    {"signal_id": "100", "signal_group": "ev_charging", "signal_name": "ChargingState"},
    {"signal_id": "200", "signal_group": "driving",     "signal_name": "VehicleSpeed"},
    {"signal_id": "999", "signal_group": "adas",        "signal_name": "TCSActive"},
    {"signal_id": "300", "signal_group": "safety",      "signal_name": "AirbagStatus"},
    {"signal_id": "50",  "signal_group": "EV Charging", "signal_name": "EVRange"},  # mixed-case
    {"signal_id": "77",  "signal_group": "lighting",    "signal_name": "HighBeam"},
    # 88 deliberately absent — no signal_id mapping
    # OEM1 gap-analysis row without signal_id — must be skipped, not raise
    {"signal_name": "OEM1GapSignal", "signal_group": "adas"},
]

# Minimal config for unit tests (avoids reading disk YAML for most cases)
_UNIT_CONFIG = {
    "alwaysKeep": {"ranges": [[300, 324], [901, 909]]},
    "models": {
        "CMS-FLEET-MODEL": {
            "baseline": True,
            "decoderManifestRef": "cms-fleet-v3",
        },
        "MERIDIAN-AZIMUTH": {
            "powertrain": "HYBRID",
            "decoderManifestRef": "meridian-azimuth-v1",
        },
        "MERIDIAN-CRESTWIND": {
            "powertrain": "EV",
            "keepSignals": [282],
            "dropSignals": [],
            "decoderManifestRef": "meridian-crestwind-v1",
        },
        "MERIDIAN-MISTRAL": {
            "powertrain": "ICE_GASOLINE",
            "keepSignals": [45],
            "dropSignals": [999],
            "decoderManifestRef": "meridian-mistral-v1",
        },
    },
}


# ---------------------------------------------------------------------------
# Helper: IDs from kept rows
# ---------------------------------------------------------------------------
def _ids(kept_rows: list) -> set:
    return {int(r["signalId"]) for r in kept_rows}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestLoadConfig:
    def test_loads_repo_yaml_without_error(self):
        """Real YAML file parses and validates cleanly."""
        cfg = load_config(_CONFIG_YAML)
        assert "models" in cfg
        assert "alwaysKeep" in cfg

    def test_all_models_have_decoder_manifest(self):
        cfg = load_config(_CONFIG_YAML)
        for name, spec in cfg["models"].items():
            assert "decoderManifestRef" in spec, f"{name} missing decoderManifestRef"

    def test_keep_drop_overlap_raises(self):
        yaml_text = textwrap.dedent("""\
            alwaysKeep:
              ranges: []
            models:
              TEST-MODEL:
                powertrain: EV
                keepSignals: [282]
                dropSignals: [282]
                decoderManifestRef: test-v1
        """)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(yaml_text)
            tmp = f.name
        try:
            with pytest.raises(ValueError, match="both keepSignals and dropSignals"):
                load_config(tmp)
        finally:
            os.unlink(tmp)

    def test_unknown_powertrain_raises(self):
        yaml_text = textwrap.dedent("""\
            alwaysKeep:
              ranges: []
            models:
              TEST-MODEL:
                powertrain: DIESEL_TURBO
                decoderManifestRef: test-v1
        """)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(yaml_text)
            tmp = f.name
        try:
            with pytest.raises(ValueError, match="unknown powertrain"):
                load_config(tmp)
        finally:
            os.unlink(tmp)

    def test_missing_decoder_manifest_raises(self):
        yaml_text = textwrap.dedent("""\
            alwaysKeep:
              ranges: []
            models:
              TEST-MODEL:
                powertrain: EV
        """)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(yaml_text)
            tmp = f.name
        try:
            with pytest.raises(ValueError, match="decoderManifestRef"):
                load_config(tmp)
        finally:
            os.unlink(tmp)


class TestSignalSet:
    def test_ev_drops_engine_signal_and_keeps_282_by_override(self):
        kept, drops = signal_set("MERIDIAN-CRESTWIND", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)
        ids = _ids(kept)
        # 64 (powertrain group) dropped for EV
        assert 64 not in ids
        assert 64 in drops
        # 282 (powertrain group) kept by keepSignals override
        assert 282 in ids

    def test_ice_keeps_45_by_override(self):
        kept, drops = signal_set("MERIDIAN-MISTRAL", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)
        ids = _ids(kept)
        # 45 (ev_specific group) would be dropped for ICE, but keepSignals:[45]
        assert 45 in ids

    def test_hybrid_keeps_all_signal_groups(self):
        kept, drops = signal_set("MERIDIAN-AZIMUTH", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)
        ids = _ids(kept)
        # HYBRID has both powertrain and ev_charging groups
        assert 64 in ids    # powertrain group
        assert 100 in ids   # ev_charging group
        # dropSignals not set → 999 kept by group (adas)
        assert 999 in ids

    def test_300_series_signal_in_ev_lacking_group_is_kept_by_always_keep(self):
        kept, drops = signal_set("MERIDIAN-CRESTWIND", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)
        ids = _ids(kept)
        # 305 is in group 'powertrain' (EV lacks), but in alwaysKeep range 300-324
        assert 305 in ids
        # 300 (safety group, also in alwaysKeep) also kept
        assert 300 in ids

    def test_baseline_keeps_all_rows(self):
        kept, drops = signal_set("CMS-FLEET-MODEL", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)
        # All SIGNAL_DECODER# rows returned — including 88 (no catalog entry)
        signal_ids = {int(r["signalId"]) for r in kept}
        expected = {1, 64, 282, 45, 305, 100, 200, 999, 300, 50, 77, 88, 324}
        assert expected == signal_ids
        assert drops == {}

    def test_drop_signals_entry_wins_over_group(self):
        # MERIDIAN-MISTRAL has dropSignals:[999]; 999 is adas group (in ICE groups)
        kept, drops = signal_set("MERIDIAN-MISTRAL", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)
        ids = _ids(kept)
        assert 999 not in ids
        assert drops[999] == "dropSignals"

    def test_unknown_model_raises(self):
        with pytest.raises(ValueError, match="Unknown model"):
            signal_set("MERIDIAN-UNKNOWN", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)

    def test_kept_rows_are_identical_objects(self):
        """kept_rows must be the same dict objects (is) from baseline_rows."""
        kept, _ = signal_set("MERIDIAN-CRESTWIND", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)
        # Build a lookup by signalId from BASELINE_ROWS
        orig_by_id = {int(r["signalId"]): r for r in BASELINE_ROWS if r.get("sk", "").startswith("SIGNAL_DECODER#")}
        for row in kept:
            sid = int(row["signalId"])
            assert row is orig_by_id[sid], f"Row {sid} is not the original object"

    def test_no_catalog_entry_drops_with_no_group_reason(self):
        kept, drops = signal_set("MERIDIAN-CRESTWIND", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)
        # signal 88 has no catalog entry
        assert 88 not in _ids(kept)
        assert drops[88] == "no catalog signal_group"

    def test_ev_keeps_ev_charging_signal_after_normalisation(self):
        """Signal 50 has group 'EV Charging'; after normalise → 'ev_charging' in EV groups."""
        kept, drops = signal_set("MERIDIAN-CRESTWIND", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)
        assert 50 in _ids(kept)

    def test_header_row_excluded_from_output(self):
        """CURRENT_BUILD row must never appear in kept_rows."""
        kept, _ = signal_set("CMS-FLEET-MODEL", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)
        for row in kept:
            assert row["sk"].startswith("SIGNAL_DECODER#"), "non-SIGNAL_DECODER# row in output"

    def test_always_keep_range_inclusive(self):
        """Boundary check: 324 (end of first range) is kept for EV despite powertrain group."""
        kept, drops = signal_set("MERIDIAN-CRESTWIND", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)
        # 324 is CUSTOM_DECODING_SIGNAL, not in catalog; alwaysKeep should still include it
        assert 324 in _ids(kept)


# ---------------------------------------------------------------------------
# LIVE tests — skipped unless LIVE_TESTS=1; architect runs these
# ---------------------------------------------------------------------------

@SKIP_LIVE
def test_live_drop_sets_match_spec_d4():
    """Assert per-powertrain drop sets against staging data (spec D4 expected values)."""
    import boto3
    import readonly_guard
    readonly_guard.install_process_guard()

    from boto3.dynamodb.types import TypeDeserializer
    td = TypeDeserializer()
    ddb = boto3.Session(region_name="us-west-2").client("dynamodb")

    def _scan_paginated(table, **kw):
        kw["TableName"] = table
        items = []
        while True:
            resp = ddb.query(**kw) if "KeyConditionExpression" in kw else ddb.scan(**kw)
            items += [{k: td.deserialize(v) for k, v in i.items()} for i in resp["Items"]]
            if "LastEvaluatedKey" not in resp:
                return items
            kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    # Read baseline decoder rows
    baseline = _scan_paginated(
        "cms-staging-decoder-manifest",
        KeyConditionExpression="pk = :p",
        ExpressionAttributeValues={":p": {"S": "DECODER#cms-fleet-v3#1"}},
    )
    # Read signal catalog
    catalog = _scan_paginated("cms-staging-signal-catalog")

    cfg = load_config()

    # HYBRID (AZIMUTH) — drops nothing
    _, drops_hybrid = signal_set("MERIDIAN-AZIMUTH", catalog, baseline, cfg)
    assert drops_hybrid == {}, f"HYBRID unexpected drops: {drops_hybrid}"

    # EV (CRESTWIND) — 10 drops after overrides
    expected_ev_drops = {64, 248, 249, 250, 251, 252, 262, 263, 265, 281}
    _, drops_ev = signal_set("MERIDIAN-CRESTWIND", catalog, baseline, cfg)
    assert set(drops_ev) == expected_ev_drops, (
        f"EV drops mismatch\n  got:      {sorted(drops_ev)}\n"
        f"  expected: {sorted(expected_ev_drops)}"
    )

    # ICE (MISTRAL / SIROCCO) — 24 drops after overrides
    expected_ice_drops = set(range(244, 248)) | set(range(253, 257)) | set(range(266, 281)) | {284}
    _, drops_ice = signal_set("MERIDIAN-MISTRAL", catalog, baseline, cfg)
    assert set(drops_ice) == expected_ice_drops, (
        f"ICE drops mismatch\n  got:      {sorted(drops_ice)}\n"
        f"  expected: {sorted(expected_ice_drops)}"
    )


def test_catalog_signal_id_types_decimal_str_int_all_match():
    """DynamoDB gives signal_id as Decimal; dumps give str; fixtures int. All three must find the group (LIVE finding)."""
    from decimal import Decimal
    cfg = load_config()
    rows = [{"signalId": "64", "sk": "SIGNAL_DECODER#Vehicle.Powertrain.Engine.Speed"}]
    for sid in (Decimal("64"), "64", 64):
        catalog = [{"signal_id": sid, "signal_group": "powertrain"}]
        kept, drops_h = signal_set("MERIDIAN-AZIMUTH", catalog, rows, cfg)
        assert drops_h == {} and kept == rows, (type(sid).__name__, drops_h)


# ---------------------------------------------------------------------------
# W4 — all 8 models pinned; cross-checked against seed_model_manifests and
#       seed_meridian_decoder_manifests (catches mut5)
# ---------------------------------------------------------------------------

class TestAllModelsPin:
    """W4: pin all 8 models' (powertrain, keepSignals, dropSignals, decoderManifestRef).

    Cross-checks:
      - decoderManifestRef against seed_model_manifests.MODEL_MANIFESTS
      - powertrain against seed_meridian_decoder_manifests.MERIDIAN_DECODER_MANIFESTS
    Mutant mut5 (ZEPHYR keepSignals→[], SIROCCO powertrain→EV) causes the pinned
    values to diverge → test fails.
    """

    # Expected shape for all 8 models (after W1 rename).
    # CMS-FLEET-MODEL uses sentinel None for fields that don't apply to baseline.
    _EXPECTED = {
        "CMS-FLEET-MODEL":    {"powertrain": None, "keepSignals": None, "dropSignals": None, "decoderManifestRef": "cms-fleet-v3"},
        "MERIDIAN-AZIMUTH":   {"powertrain": "HYBRID",       "keepSignals": [],    "dropSignals": [], "decoderManifestRef": "meridian-azimuth-v1"},
        "MERIDIAN-WINDROSE":  {"powertrain": "EV",           "keepSignals": [282], "dropSignals": [], "decoderManifestRef": "meridian-windrose-v1"},
        "MERIDIAN-TRAILWIND": {"powertrain": "EV",           "keepSignals": [282], "dropSignals": [], "decoderManifestRef": "meridian-trailwind-v1"},
        "MERIDIAN-CRESTWIND": {"powertrain": "EV",           "keepSignals": [282], "dropSignals": [], "decoderManifestRef": "meridian-crestwind-v1"},
        "MERIDIAN-ZEPHYR":    {"powertrain": "EV",           "keepSignals": [282], "dropSignals": [], "decoderManifestRef": "meridian-zephyr-v1"},
        "MERIDIAN-MISTRAL":   {"powertrain": "ICE_GASOLINE", "keepSignals": [45],  "dropSignals": [], "decoderManifestRef": "meridian-mistral-v1"},
        "MERIDIAN-SIROCCO":   {"powertrain": "ICE_DIESEL",   "keepSignals": [45],  "dropSignals": [], "decoderManifestRef": "meridian-sirocco-v1"},
    }

    def test_yaml_has_exactly_8_models(self):
        cfg = load_config(_CONFIG_YAML)
        assert len(cfg["models"]) == 8, (
            f"expected 8 models; got {list(cfg['models'])}"
        )

    def test_all_8_models_pinned_values(self):
        """Pin all 8 models' powertrain/keepSignals/dropSignals/decoderManifestRef.

        Mutant mut5: ZEPHYR keepSignals→[], SIROCCO powertrain→EV.
        Both deviate from _EXPECTED → assertion fails on the first mismatch.
        """
        cfg = load_config(_CONFIG_YAML)
        for name, exp in self._EXPECTED.items():
            spec = cfg["models"][name]
            assert spec.get("decoderManifestRef") == exp["decoderManifestRef"], (
                f"{name}: decoderManifestRef {spec.get('decoderManifestRef')!r} != {exp['decoderManifestRef']!r}"
            )
            if exp["powertrain"] is None:
                assert spec.get("baseline"), f"{name} should be baseline"
            else:
                assert spec.get("powertrain") == exp["powertrain"], (
                    f"{name}: powertrain {spec.get('powertrain')!r} != {exp['powertrain']!r}"
                )
                assert spec.get("keepSignals", []) == exp["keepSignals"], (
                    f"{name}: keepSignals {spec.get('keepSignals')!r} != {exp['keepSignals']!r}"
                )
                assert spec.get("dropSignals", []) == exp["dropSignals"], (
                    f"{name}: dropSignals {spec.get('dropSignals')!r} != {exp['dropSignals']!r}"
                )

    def test_decoder_manifest_ref_matches_seed_model_manifests(self):
        """decoderManifestRef in YAML matches seed_model_manifests.MODEL_MANIFESTS.

        Read from the actual seed file (don't copy). Catches mut5 on the ref.
        """
        # seed_model_manifests calls STS at import time; load it with boto3 stubbed, as
        # tests/test_model_manifests_seed.py does, so this unit test never reaches AWS (review g2 cycle 2 W-N3).
        import importlib, sys as _sys  # noqa: PLC0415,E401
        from unittest.mock import MagicMock, patch  # noqa: PLC0415
        _mock = MagicMock()
        _mock.client.return_value.get_caller_identity.return_value = {"Account": "123456789012"}
        _mock.Session.return_value.resource.return_value.Table.return_value = MagicMock()
        with patch.dict("sys.modules", {"boto3": _mock}):
            _sys.modules.pop("seed_model_manifests", None)
            _smm = importlib.import_module("seed_model_manifests")
        _sys.modules.pop("seed_model_manifests", None)  # don't leak the stubbed module to later tests
        ref_by_name = {m["modelManifestName"]: m["decoderManifestRef"] for m in _smm.MODEL_MANIFESTS}

        cfg = load_config(_CONFIG_YAML)
        for name, spec in cfg["models"].items():
            if name not in ref_by_name:
                continue  # only Meridian models appear in seed_model_manifests
            assert spec["decoderManifestRef"] == ref_by_name[name], (
                f"{name}: YAML decoderManifestRef {spec['decoderManifestRef']!r} "
                f"!= seed_model_manifests {ref_by_name[name]!r}"
            )

    def test_powertrain_matches_seed_meridian_decoder_manifests(self):
        """powertrain in YAML matches MERIDIAN_DECODER_MANIFESTS[*].powertrain.

        Read from the actual seed file (don't copy). Catches mut5 on powertrain.
        """
        import seed_meridian_decoder_manifests as _smd  # noqa: PLC0415
        pt_by_name = {m["modelName"]: m["powertrain"] for m in _smd.MERIDIAN_DECODER_MANIFESTS}

        cfg = load_config(_CONFIG_YAML)
        for name, spec in cfg["models"].items():
            if spec.get("baseline"):
                continue
            assert name in pt_by_name, (
                f"{name} not found in MERIDIAN_DECODER_MANIFESTS — seed file is missing this model"
            )
            assert spec["powertrain"] == pt_by_name[name], (
                f"{name}: YAML powertrain {spec['powertrain']!r} "
                f"!= MERIDIAN_DECODER_MANIFESTS {pt_by_name[name]!r}"
            )


# ---------------------------------------------------------------------------
# W8 — dropSignals beats alwaysKeep (order: keep → drop → always → group)
# ---------------------------------------------------------------------------

class TestDropSignalsBeatsAlwaysKeep:
    """W8: dropSignals is applied before alwaysKeep, so a correction-by-file-edit works.

    Signal 305 (Engine.MisfireCount) is in alwaysKeep 300-324.  With the new
    order (keep → drop → always → group), dropSignals:[305] removes it even
    though it would otherwise be in alwaysKeep.
    """

    _W8_CONFIG = {
        "alwaysKeep": {"ranges": [[300, 324]]},
        "models": {
            "CMS-FLEET-MODEL": {
                "baseline": True,
                "decoderManifestRef": "cms-fleet-v3",
            },
            "MERIDIAN-CRESTWIND": {
                "powertrain": "EV",
                "keepSignals": [282],
                "dropSignals": [305],
                "decoderManifestRef": "meridian-crestwind-v1",
            },
        },
    }

    def test_drop_signals_beats_always_keep(self):
        """dropSignals:[305] on EV model drops signal 305 even though 305 is in alwaysKeep.

        Before the W8 fix (old order: keep→always→drop→group), 305 is caught by
        alwaysKeep before dropSignals is checked, so it stays kept.
        After the fix (new order: keep→drop→always→group), 305 hits dropSignals
        first and is dropped.
        """
        kept, drops = signal_set("MERIDIAN-CRESTWIND", CATALOG, BASELINE_ROWS, self._W8_CONFIG)
        ids = _ids(kept)
        assert 305 not in ids, (
            "signal 305 should be dropped by dropSignals:[305] even though it's in "
            "alwaysKeep 300-324 — dropSignals must beat alwaysKeep"
        )
        assert drops.get(305) == "dropSignals", (
            f"drops[305]={drops.get(305)!r}; expected 'dropSignals'"
        )

    def test_keep_drop_overlap_still_refused(self):
        """keep∩drop remains a load_config error regardless of the new order."""
        import textwrap, tempfile  # noqa: E401
        yaml_text = textwrap.dedent("""\
            alwaysKeep:
              ranges: [[300, 324]]
            models:
              TEST-MODEL:
                powertrain: EV
                keepSignals: [305]
                dropSignals: [305]
                decoderManifestRef: test-v1
        """)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(yaml_text)
            tmp = f.name
        try:
            with pytest.raises(ValueError, match="both keepSignals and dropSignals"):
                load_config(tmp)
        finally:
            os.unlink(tmp)

    def test_always_keep_still_beats_group(self):
        """alwaysKeep still wins over group for signals NOT in dropSignals."""
        kept, drops = signal_set("MERIDIAN-CRESTWIND", CATALOG, BASELINE_ROWS, self._W8_CONFIG)
        ids = _ids(kept)
        # 300 is in alwaysKeep and NOT in dropSignals → kept despite EV lacking safety group
        assert 300 in ids, (
            "signal 300 (alwaysKeep, not in dropSignals) must still be kept for EV"
        )


# ---------------------------------------------------------------------------
# Suggestions — exact kept sets per powertrain; raises on unknown signal_id
# ---------------------------------------------------------------------------

class TestExactKeptSets:
    """Suggestion: fixture asserts exact kept sets per powertrain."""

    def test_ev_exact_kept_set(self):
        """EV keeps exactly: alwaysKeep + keepSignals:[282] + adas + ev_specific + ev_charging + driving + lighting."""
        kept, _ = signal_set("MERIDIAN-CRESTWIND", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)
        ids = _ids(kept)
        # From BASELINE_ROWS/CATALOG, CRESTWIND (EV, keepSignals:[282], dropSignals:[]):
        #  1   adas       → kept by group (EV has adas)
        #  64  powertrain → dropped (EV lacks powertrain group)
        #  282 powertrain → kept by keepSignals (overrides group drop)
        #  45  ev_specific → kept by group (ev_specific is in EV profile)
        #  305 powertrain → kept by alwaysKeep 300-324
        #  100 ev_charging → kept by group
        #  200 driving    → kept by group
        #  999 adas       → kept by group (not in dropSignals for CRESTWIND)
        #  300 safety     → kept by alwaysKeep 300-324
        #  50  ev_charging → kept by group (after normalise)
        #  77  lighting   → kept by group
        #  88  no catalog → dropped
        #  324 custom     → kept by alwaysKeep 300-324
        expected = {1, 282, 45, 305, 100, 200, 999, 300, 50, 77, 324}
        assert ids == expected, (
            f"EV exact kept set mismatch\n  got:      {sorted(ids)}\n  expected: {sorted(expected)}"
        )

    def test_ice_exact_kept_set(self):
        """ICE keeps exactly: alwaysKeep + keepSignals:[45] + adas + powertrain + driving + lighting."""
        kept, _ = signal_set("MERIDIAN-MISTRAL", CATALOG, BASELINE_ROWS, _UNIT_CONFIG)
        ids = _ids(kept)
        # ICE profile: powertrain, adas, driving, lighting + keepSignals:[45] + alwaysKeep
        # dropSignals:[999] removes 999 (adas group, would otherwise be kept by group)
        #  1   adas      → kept by group
        #  64  powertrain → kept by group
        #  282 powertrain → kept by group (not in drop)
        #  45  ev_specific → kept by keepSignals
        #  305 powertrain → kept by alwaysKeep (and powertrain in ICE profile anyway)
        #  100 ev_charging → dropped (not in ICE profile)
        #  200 driving   → kept by group
        #  999 adas      → dropped by dropSignals
        #  300 safety    → kept by alwaysKeep
        #  50  ev_charging → dropped (not in ICE profile)
        #  77  lighting  → kept by group
        #  88  no catalog → dropped
        #  324 (custom)  → kept by alwaysKeep
        expected = {1, 64, 282, 45, 305, 200, 300, 77, 324}
        assert ids == expected, (
            f"ICE exact kept set mismatch\n  got:      {sorted(ids)}\n  expected: {sorted(expected)}"
        )


class TestSignalSetRaisesOnUnknownKeepDropId:
    """Suggestion: raise on keepSignals/dropSignals ID with no row in baseline_rows (typo guard)."""

    _CONFIG_BAD_KEEP = {
        "alwaysKeep": {"ranges": []},
        "models": {
            "CMS-FLEET-MODEL": {"baseline": True, "decoderManifestRef": "cms-fleet-v3"},
            "MERIDIAN-CRESTWIND": {
                "powertrain": "EV",
                "keepSignals": [9999],   # 9999 not in BASELINE_ROWS
                "dropSignals": [],
                "decoderManifestRef": "meridian-crestwind-v1",
            },
        },
    }

    _CONFIG_BAD_DROP = {
        "alwaysKeep": {"ranges": []},
        "models": {
            "CMS-FLEET-MODEL": {"baseline": True, "decoderManifestRef": "cms-fleet-v3"},
            "MERIDIAN-CRESTWIND": {
                "powertrain": "EV",
                "keepSignals": [],
                "dropSignals": [8888],   # 8888 not in BASELINE_ROWS
                "decoderManifestRef": "meridian-crestwind-v1",
            },
        },
    }

    def test_keep_signals_unknown_id_raises(self):
        """keepSignals containing an ID absent from baseline_rows raises ValueError."""
        with pytest.raises(ValueError, match="keepSignals contains ID 9999"):
            signal_set("MERIDIAN-CRESTWIND", CATALOG, BASELINE_ROWS, self._CONFIG_BAD_KEEP)

    def test_drop_signals_unknown_id_raises(self):
        """dropSignals containing an ID absent from baseline_rows raises ValueError."""
        with pytest.raises(ValueError, match="dropSignals contains ID 8888"):
            signal_set("MERIDIAN-CRESTWIND", CATALOG, BASELINE_ROWS, self._CONFIG_BAD_DROP)


# ---------------------------------------------------------------------------
# T3.1: OBD-PID powertrain filtering and alwaysKeep [1300, 1350]
# ---------------------------------------------------------------------------

def _obd_row(signal_id: int, name: str) -> dict:
    """Make a minimal SIGNAL_DECODER# OBD row."""
    return {
        "pk": "DECODER#cms-fleet-v3#1",
        "sk": f"SIGNAL_DECODER#{name}",
        "signalId": str(signal_id),
        "signalDecoderType": "OBD_SIGNAL",
        "decoderManifestName": "cms-fleet-v3",
        "fullyQualifiedName": name,
        "interfaceId": "0",
    }


# OBD baseline rows: PIDs 0x04(1004), 0x05(1005), 0x0C(1012), 0x0D(1013),
#                        0x42(1066), 0x46(1070), 0x5B(1091)
_OBD_BASELINE_ROWS = [
    _obd_row(1004, "Vehicle.OBD.EngineLoad"),
    _obd_row(1005, "Vehicle.OBD.CoolantTemperature"),
    _obd_row(1012, "Vehicle.OBD.EngineSpeed"),
    _obd_row(1013, "Vehicle.OBD.Speed"),
    _obd_row(1066, "Vehicle.OBD.ControlModuleVoltage"),
    _obd_row(1070, "Vehicle.OBD.AmbientAirTemperature"),
    _obd_row(1091, "Vehicle.OBD.HybridBatteryRemaining"),
]

# A SOME/IP sensor row (ID 1317) + request row (ID 1350) for alwaysKeep testing
_SOMEIP_ROW = _custom_row(1317, "Vehicle.ExampleSomeipInterface.A1.S")
_REQUEST_ROW = _row(1350, "Vehicle.Cms.StoredDataUploadRequest")

_T31_BASELINE = BASELINE_ROWS + _OBD_BASELINE_ROWS + [_SOMEIP_ROW, _REQUEST_ROW]

# Config with alwaysKeep including [1300, 1350]
_T31_CONFIG = {
    "alwaysKeep": {"ranges": [[300, 324], [901, 909], [1300, 1350]]},
    "models": {
        "CMS-FLEET-MODEL":   {"baseline": True, "decoderManifestRef": "cms-fleet-v3"},
        "MERIDIAN-AZIMUTH":  {"powertrain": "HYBRID",       "decoderManifestRef": "meridian-azimuth-v1"},
        "MERIDIAN-CRESTWIND":{"powertrain": "EV",           "keepSignals": [282], "dropSignals": [],
                              "decoderManifestRef": "meridian-crestwind-v1"},
        "MERIDIAN-MISTRAL":  {"powertrain": "ICE_GASOLINE", "keepSignals": [45],  "dropSignals": [],
                              "decoderManifestRef": "meridian-mistral-v1"},
    },
}

# OBD PIDs the EV model should keep (signalId = 1000 + PID):
_EV_KEEP_OBD_IDS = {1013, 1066, 1070, 1091}
# OBD PIDs EV must NOT keep:
_EV_DROP_OBD_IDS = {1004, 1005, 1012}


class TestOBDPowertrainFiltering:
    """T3.1 MUST 4: EV keeps only pids 0x0D/0x42/0x46/0x5B; HYBRID/ICE keep all."""

    def test_ev_keeps_only_ev_obd_pids(self):
        """MUTANT guard: EV keeps exactly pids 0x0D/0x42/0x46/0x5B; dropping 0x04/0x05/0x0C.

        Mutant: EV keeping PID 0x0C (signalId=1012) → assertion fails.
        """
        kept, drops = signal_set("MERIDIAN-CRESTWIND", CATALOG, _T31_BASELINE, _T31_CONFIG)
        ids = _ids(kept)
        # EV OBD keeps
        assert 1013 in ids, "EV must keep PID 0x0D (signalId 1013)"
        assert 1066 in ids, "EV must keep PID 0x42 (signalId 1066)"
        assert 1070 in ids, "EV must keep PID 0x46 (signalId 1070)"
        assert 1091 in ids, "EV must keep PID 0x5B (signalId 1091)"
        # EV OBD drops
        assert 1004 not in ids, "EV must drop PID 0x04 (EngineLoad)"
        assert 1005 not in ids, "EV must drop PID 0x05 (CoolantTemperature)"
        assert 1012 not in ids, "EV must drop PID 0x0C (EngineSpeed)"
        # Drops recorded
        assert drops[1004] == "OBD PID not in EV profile"

    def test_hybrid_keeps_all_obd_pids(self):
        """HYBRID keeps every OBD row."""
        kept, drops = signal_set("MERIDIAN-AZIMUTH", CATALOG, _T31_BASELINE, _T31_CONFIG)
        ids = _ids(kept)
        for sid in {1004, 1005, 1012, 1013, 1066, 1070, 1091}:
            assert sid in ids, f"HYBRID must keep OBD signalId {sid}"

    def test_ice_keeps_all_obd_pids(self):
        """ICE keeps every OBD row."""
        kept, drops = signal_set("MERIDIAN-MISTRAL", CATALOG, _T31_BASELINE, _T31_CONFIG)
        ids = _ids(kept)
        for sid in {1004, 1005, 1012, 1013, 1066, 1070, 1091}:
            assert sid in ids, f"ICE must keep OBD signalId {sid}"

    def test_explicit_keep_wins_over_ev_obd_filter(self):
        """An OBD PID not in the EV set is still kept if it's in keepSignals."""
        cfg = {
            "alwaysKeep": {"ranges": []},
            "models": {
                "CMS-FLEET-MODEL": {"baseline": True, "decoderManifestRef": "cms-fleet-v3"},
                "MERIDIAN-EV-KEEP": {
                    "powertrain": "EV",
                    "keepSignals": [1004],  # explicit keep overrides EV OBD filter
                    "dropSignals": [],
                    "decoderManifestRef": "test-v1",
                },
            },
        }
        kept, drops = signal_set("MERIDIAN-EV-KEEP", CATALOG, _T31_BASELINE, cfg)
        ids = _ids(kept)
        assert 1004 in ids, "keepSignals must override EV OBD filter"

    def test_explicit_drop_wins_over_hybrid_obd_keep(self):
        """An OBD PID that HYBRID normally keeps is dropped if in dropSignals."""
        cfg = {
            "alwaysKeep": {"ranges": []},
            "models": {
                "CMS-FLEET-MODEL": {"baseline": True, "decoderManifestRef": "cms-fleet-v3"},
                "MERIDIAN-HY-DROP": {
                    "powertrain": "HYBRID",
                    "keepSignals": [],
                    "dropSignals": [1004],  # explicit drop overrides HYBRID keep
                    "decoderManifestRef": "test-v1",
                },
            },
        }
        kept, drops = signal_set("MERIDIAN-HY-DROP", CATALOG, _T31_BASELINE, cfg)
        ids = _ids(kept)
        assert 1004 not in ids, "dropSignals must override HYBRID OBD keep"


class TestAlwaysKeep1300to1350:
    """T3.1 MUST 4: alwaysKeep range [1300, 1350] keeps SOME/IP sensors + request signal."""

    def test_someip_signal_kept_by_always_keep(self):
        """SOME/IP signal 1317 is in [1300, 1350] → kept for EV despite lacking a group."""
        kept, drops = signal_set("MERIDIAN-CRESTWIND", CATALOG, _T31_BASELINE, _T31_CONFIG)
        ids = _ids(kept)
        assert 1317 in ids, "SOME/IP signal 1317 must be in alwaysKeep [1300, 1350]"

    def test_request_signal_kept_by_always_keep(self):
        """StoredDataUploadRequest (ID 1350) is in [1300, 1350] → kept for EV."""
        kept, drops = signal_set("MERIDIAN-CRESTWIND", CATALOG, _T31_BASELINE, _T31_CONFIG)
        ids = _ids(kept)
        assert 1350 in ids, "StoredDataUploadRequest (1350) must be in alwaysKeep [1300, 1350]"

    def test_always_keep_range_in_yaml(self):
        """The real fwe_model_manifests.yaml includes [1300, 1350] in alwaysKeep."""
        cfg = load_config(_CONFIG_YAML)
        ranges = cfg.get("alwaysKeep", {}).get("ranges", [])
        assert [1300, 1350] in ranges, (
            f"alwaysKeep ranges must include [1300, 1350]; got {ranges}"
        )


def test_ev_obd_signal_ids_match_the_simulated_ev_ecu():
    """The EV OBD keep-set is the simulated ECU's EV PID table (spec D2), signal ID = 1000 + PID.
    Architect check of T3.1: keeps the two lists from drifting apart."""
    from services.simulation import obd_pids
    from deployment.scripts import fwe_model_manifest_content as fmc
    assert fmc._EV_OBD_SIGNAL_IDS == frozenset(1000 + p for p in obd_pids.supported_pids("ev"))


class TestAlwaysKeep1331to1337:
    """T12.1: the real fwe_model_manifests.yaml keeps IDs 1331-1337 for every model (EV and ICE).

    These are the SOME/IP actuator signal IDs, in the alwaysKeep [1300, 1350] range.
    """

    def test_yaml_always_keep_includes_1300_to_1350(self):
        """The real YAML has [1300, 1350] in alwaysKeep, which covers 1331-1337."""
        cfg = load_config(_CONFIG_YAML)
        ranges = cfg.get("alwaysKeep", {}).get("ranges", [])
        assert [1300, 1350] in ranges, (
            f"alwaysKeep must include [1300, 1350] (covers SOME/IP actuators 1331-1337); got {ranges}"
        )

    def test_actuator_ids_kept_for_ev_model(self):
        """IDs 1331-1337 are in alwaysKeep [1300, 1350] → kept for the EV model."""
        cfg = load_config(_CONFIG_YAML)
        # Include keepSignals row (282) for MERIDIAN-CRESTWIND so signal_set doesn't raise
        act_rows = [
            {
                "pk": "DECODER#cms-fleet-v3#1",
                "sk": "SIGNAL_DECODER#Vehicle.Powertrain.Transmission.DriveMode",
                "signalId": "282",
                "signalDecoderType": "CAN_SIGNAL_DECODER",
                "decoderManifestName": "cms-fleet-v3",
                "fullyQualifiedName": "Vehicle.Powertrain.Transmission.DriveMode",
            },
        ] + [
            {
                "pk": "DECODER#cms-fleet-v3#1",
                "sk": f"SIGNAL_DECODER#Vehicle.actuator{n}",
                "signalId": str(sid),
                "signalDecoderType": "CUSTOM_DECODING_SIGNAL",
                "decoderManifestName": "cms-fleet-v3",
                "fullyQualifiedName": f"Vehicle.actuator{n}",
            }
            for n, sid in [(1, 1331), (2, 1332), (3, 1333), (4, 1334), (5, 1335), (9, 1336), (20, 1337)]
        ]
        catalog = []  # no catalog entries → all would drop without alwaysKeep
        kept, drops = signal_set("MERIDIAN-CRESTWIND", catalog, act_rows, cfg)
        kept_ids = {int(r["signalId"]) for r in kept}
        for sid in range(1331, 1338):
            assert sid in kept_ids, (
                f"actuator signal ID {sid} must be kept by alwaysKeep [1300, 1350] for EV"
            )

    def test_actuator_ids_kept_for_ice_model(self):
        """IDs 1331-1337 are in alwaysKeep [1300, 1350] → kept for the ICE model."""
        cfg = load_config(_CONFIG_YAML)
        # Include keepSignals row (45) for MERIDIAN-MISTRAL so signal_set doesn't raise
        act_rows = [
            {
                "pk": "DECODER#cms-fleet-v3#1",
                "sk": "SIGNAL_DECODER#Vehicle.Powertrain.Battery.Voltage",
                "signalId": "45",
                "signalDecoderType": "CAN_SIGNAL_DECODER",
                "decoderManifestName": "cms-fleet-v3",
                "fullyQualifiedName": "Vehicle.Powertrain.Battery.Voltage",
            },
        ] + [
            {
                "pk": "DECODER#cms-fleet-v3#1",
                "sk": f"SIGNAL_DECODER#Vehicle.actuator{n}",
                "signalId": str(sid),
                "signalDecoderType": "CUSTOM_DECODING_SIGNAL",
                "decoderManifestName": "cms-fleet-v3",
                "fullyQualifiedName": f"Vehicle.actuator{n}",
            }
            for n, sid in [(1, 1331), (2, 1332), (3, 1333), (4, 1334), (5, 1335), (9, 1336), (20, 1337)]
        ]
        catalog = []
        kept, drops = signal_set("MERIDIAN-MISTRAL", catalog, act_rows, cfg)
        kept_ids = {int(r["signalId"]) for r in kept}
        for sid in range(1331, 1338):
            assert sid in kept_ids, (
                f"actuator signal ID {sid} must be kept by alwaysKeep [1300, 1350] for ICE"
            )
