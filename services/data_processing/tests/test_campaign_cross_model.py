# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red-phase tests for route_for_manifest and coverage_by_model (spec D5, 2c T1.4b).

Each routing vector in campaign_model_routing_vectors.json is exercised by
calling route_for_manifest with row = vector.row merged with vector.content
and manifest = manifests[vector.car].

coverage_by_model cases: AZIMUTH (published), WINDROSE (published), TRAILWIND
(unpublished -> fallback to baseline) for content collecting [66, 251] with
condition signal(251) > 10.

All assertion tests FAIL in the red phase because the stubs return trivially
true/empty results regardless of routing rules.
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.normpath(os.path.join(_HERE, "..", "..", ".."))
_LAMBDA = os.path.join(os.path.dirname(_HERE), "lambda")
if _LAMBDA not in sys.path:
    sys.path.insert(0, _LAMBDA)

_ROUTING_PATH = os.path.join(
    _REPO, "modules", "flink", "src", "test", "resources",
    "campaign_model_routing_vectors.json",
)

# ---------------------------------------------------------------------------
# Load vectors
# ---------------------------------------------------------------------------
with open(_ROUTING_PATH, encoding="utf-8") as _f:
    _RD = json.load(_f)

_BASELINE: str = _RD["baseline"]
_MANIFESTS: dict = _RD["manifests"]   # name -> {baseName, syncId, signalIds}
_ROUTING_VECTORS: list = _RD["vectors"]

# ---------------------------------------------------------------------------
# Import under test
# ---------------------------------------------------------------------------
from campaign_validation import route_for_manifest, coverage_by_model  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Parametrized routing-vector tests
# ---------------------------------------------------------------------------


def _make_row(v: dict) -> dict:
    """Merge vector row fields with content fields."""
    return {**v["row"], **v["content"]}


@pytest.mark.parametrize(
    "v", _ROUTING_VECTORS, ids=[v["name"] for v in _ROUTING_VECTORS]
)
def test_route_for_manifest_vector(v):
    """Each routing vector: row = row+content, manifest = car's manifest."""
    row = _make_row(v)
    manifest = _MANIFESTS[v["car"]]

    result = route_for_manifest(row, manifest, baseline=_BASELINE)

    expect = v["expect"]
    assert result["sent"] == expect["sent"], (
        f"[{v['name']}] sent: expected {expect['sent']}, got {result['sent']}"
    )
    assert result["code"] == expect.get("code"), (
        f"[{v['name']}] code: expected {expect.get('code')!r}, got {result['code']!r}"
    )
    if expect["sent"]:
        assert result["undecodableSignals"] == expect.get("undecodableSignals", []), (
            f"[{v['name']}] undecodableSignals: "
            f"expected {expect.get('undecodableSignals', [])}, got {result['undecodableSignals']}"
        )


# ---------------------------------------------------------------------------
# 2. coverage_by_model cases
# ---------------------------------------------------------------------------

# Content: collect [66, 251] with condition signal(251) > 10
_COV_CONTENT = {
    "collectionScheme": {
        "type": "CONDITION_BASED",
        "conditionExpression": "signal(251) > 10",
        "minimumIntervalMs": 1000,
    },
    "signalsToCollect": [66, 251],
}

# Models for coverage: AZIMUTH (published), WINDROSE (published), TRAILWIND (unpublished)
# Each entry: modelManifestName and decoderManifestRef
_COV_MODELS = [
    {"modelManifestName": "MERIDIAN-AZIMUTH", "modelManifestVersion": "1",
     "status": "ACTIVE", "decoderManifestRef": "meridian-azimuth-v1"},
    {"modelManifestName": "MERIDIAN-WINDROSE", "modelManifestVersion": "1",
     "status": "ACTIVE", "decoderManifestRef": "meridian-windrose-v1"},
    {"modelManifestName": "MERIDIAN-TRAILWIND", "modelManifestVersion": "1",
     "status": "ACTIVE", "decoderManifestRef": "meridian-trailwind-v1"},
]

# Manifests available: azimuth and windrose published, trailwind not published
_COV_MANIFESTS = {
    "cms-fleet-v3": _MANIFESTS["baseline"],
    "meridian-azimuth-v1": _MANIFESTS["azimuth"],
    "meridian-windrose-v1": _MANIFESTS["windrose"],
    # trailwind intentionally absent (not published)
}


def _find_coverage(results: list, model_name: str) -> dict | None:
    for entry in results:
        if entry.get("modelManifestName") == model_name:
            return entry
    return None


def test_coverage_azimuth_condition_decodable():
    """AZIMUTH: signal 251 is in its manifest, conditionDecodable True, undecodable []."""
    results = coverage_by_model(_COV_CONTENT, _COV_MODELS, _COV_MANIFESTS, _BASELINE)
    az = _find_coverage(results, "MERIDIAN-AZIMUTH")
    assert az is not None, "MERIDIAN-AZIMUTH entry missing from coverage_by_model result"
    assert az.get("conditionDecodable") is True, (
        f"AZIMUTH conditionDecodable: expected True, got {az.get('conditionDecodable')!r}"
    )
    assert az.get("undecodableSignals") == [], (
        f"AZIMUTH undecodableSignals: expected [], got {az.get('undecodableSignals')}"
    )


def test_coverage_windrose_condition_undecodable():
    """WINDROSE: signal 251 absent from manifest, conditionDecodable False, undecodable [251]."""
    results = coverage_by_model(_COV_CONTENT, _COV_MODELS, _COV_MANIFESTS, _BASELINE)
    wr = _find_coverage(results, "MERIDIAN-WINDROSE")
    assert wr is not None, "MERIDIAN-WINDROSE entry missing from coverage_by_model result"
    assert wr.get("conditionDecodable") is False, (
        f"WINDROSE conditionDecodable: expected False, got {wr.get('conditionDecodable')!r}"
    )
    assert wr.get("undecodableSignals") == [251], (
        f"WINDROSE undecodableSignals: expected [251], got {wr.get('undecodableSignals')}"
    )


def test_coverage_trailwind_fallback_to_baseline():
    """TRAILWIND: not published, falls back to baseline; conditionDecodable True (251 in baseline), undecodable []."""
    results = coverage_by_model(_COV_CONTENT, _COV_MODELS, _COV_MANIFESTS, _BASELINE)
    tw = _find_coverage(results, "MERIDIAN-TRAILWIND")
    assert tw is not None, "MERIDIAN-TRAILWIND entry missing from coverage_by_model result"
    assert tw.get("decoderManifest") == _BASELINE or tw.get("decoderManifestSyncId", "").startswith(_BASELINE), (
        f"TRAILWIND decoderManifest: expected {_BASELINE!r}, got {tw.get('decoderManifest')!r}"
    )
    assert tw.get("fallbackReason") == "meridian-trailwind-v1 not published", (
        f"TRAILWIND fallbackReason: expected 'meridian-trailwind-v1 not published', "
        f"got {tw.get('fallbackReason')!r}"
    )
    assert tw.get("conditionDecodable") is True, (
        f"TRAILWIND conditionDecodable (via baseline): expected True, got {tw.get('conditionDecodable')!r}"
    )
    assert tw.get("undecodableSignals") == [], (
        f"TRAILWIND undecodableSignals: expected [], got {tw.get('undecodableSignals')}"
    )


# ---------------------------------------------------------------------------
# 3. coverage_by_model must not Scan the vehicles table
# ---------------------------------------------------------------------------


# test_coverage_never_scans_vehicles_table moved to T5.2 (review g1 W3): coverage_by_model takes its data as
# arguments, so only the route (GET /campaigns/{id}, assign) could scan; T5.2 tests it there.


# ---------------------------------------------------------------------------
# Imports for added tests (T5.1a)
# ---------------------------------------------------------------------------
import ast

from campaign_validation import select_active_models, resolve_model_base  # noqa: E402

_RESOLUTION_PATH = os.path.join(
    _REPO, "modules", "flink", "src", "test", "resources",
    "manifest_resolution_vectors.json",
)
with open(_RESOLUTION_PATH, encoding="utf-8") as _rf:
    _RES = json.load(_rf)
_RESOLUTION_VECTORS: list = _RES["vectors"]
_RES_BASELINE: str = _RES["baseline"]


# ---------------------------------------------------------------------------
# MUST 1: reason key — javaReason exact match; content refusal starts with code
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "v", _ROUTING_VECTORS, ids=[v["name"] for v in _ROUTING_VECTORS]
)
def test_route_for_manifest_reason(v):
    """reason must equal javaReason where present, else start with the error code."""
    row = _make_row(v)
    manifest = _MANIFESTS[v["car"]]
    result = route_for_manifest(row, manifest, baseline=_BASELINE)
    expect = v["expect"]
    if "javaReason" in expect:
        assert result.get("reason") == expect["javaReason"], (
            f"[{v['name']}] reason: expected {expect['javaReason']!r}, got {result.get('reason')!r}"
        )
    elif not expect["sent"]:
        code = expect.get("code", "")
        assert result.get("reason", "").startswith(code), (
            f"[{v['name']}] reason: expected start with {code!r}, got {result.get('reason')!r}"
        )


# ---------------------------------------------------------------------------
# MUST 2: blank pin / blank legacy treated as absent
# ---------------------------------------------------------------------------

def test_blank_pin_treated_as_absent():
    """A blank restrictToDecoderManifest must not trigger RESTRICTED."""
    row = {
        "campaignName": "rt-blank-pin",
        "restrictToDecoderManifest": "",
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 10000},
        "signalsToCollect": [66],
    }
    result = route_for_manifest(row, _MANIFESTS["azimuth"], baseline=_BASELINE)
    assert result["sent"] is True, f"blank pin should be absent; got code={result['code']!r}"
    assert result["code"] is None


def test_blank_legacy_treated_as_absent():
    """A blank decoderManifestId (non-baseline) must not trigger LEGACY_MANIFEST_ID."""
    row = {
        "campaignName": "rt-blank-legacy",
        "decoderManifestId": "",
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 10000},
        "signalsToCollect": [66],
    }
    result = route_for_manifest(row, _MANIFESTS["azimuth"], baseline=_BASELINE)
    assert result["sent"] is True, f"blank legacy should be absent; got code={result['code']!r}"
    assert result["code"] is None


# ---------------------------------------------------------------------------
# MUST 3: resolve_model_base + select_active_models reproduce every resolution vector
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "v", _RESOLUTION_VECTORS, ids=[v["name"] for v in _RESOLUTION_VECTORS]
)
def test_resolve_model_base_vector(v):
    """select_active_models + resolve_model_base must reproduce baseName and fallbackReason."""
    model_rows = v.get("models", [])
    model_refs = select_active_models(model_rows)
    vehicle = v.get("vehicle")
    model_name = vehicle.get("modelManifestName") if vehicle else None
    published_bases = set(v["pointers"].keys())
    base, fallback_reason = resolve_model_base(model_name, model_refs, published_bases, _RES_BASELINE)
    assert base == v["expect"]["baseName"], (
        f"[{v['name']}] baseName: expected {v['expect']['baseName']!r}, got {base!r}"
    )
    if v["expect"]["outcome"] == "RESOLVED":
        assert fallback_reason == v["expect"].get("fallbackReason"), (
            f"[{v['name']}] fallbackReason: expected {v['expect'].get('fallbackReason')!r}, "
            f"got {fallback_reason!r}"
        )


# ---------------------------------------------------------------------------
# MUST 4 (additional): coverage_by_model pinned content, sort, inactive, syncId
# ---------------------------------------------------------------------------

def test_coverage_pinned_content_restricted_on_other_models():
    """content pinned to AZIMUTH → AZIMUTH sent (code None), WINDROSE RESTRICTED."""
    pinned_content = {
        "restrictToDecoderManifest": "meridian-azimuth-v1",
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 10000},
        "signalsToCollect": [66],
    }
    results = coverage_by_model(pinned_content, _COV_MODELS, _COV_MANIFESTS, _BASELINE)
    az = _find_coverage(results, "MERIDIAN-AZIMUTH")
    wr = _find_coverage(results, "MERIDIAN-WINDROSE")
    assert az is not None, "MERIDIAN-AZIMUTH missing from coverage"
    assert az["code"] is None, f"AZIMUTH should be sent (pin matches); got code={az['code']!r}"
    assert wr is not None, "MERIDIAN-WINDROSE missing from coverage"
    assert wr["code"] == "RESTRICTED", (
        f"WINDROSE should be RESTRICTED (pin to AZIMUTH); got code={wr['code']!r}"
    )


def test_coverage_sorted_by_name():
    """coverage_by_model entries must be sorted by modelManifestName."""
    results = coverage_by_model(_COV_CONTENT, _COV_MODELS, _COV_MANIFESTS, _BASELINE)
    names = [e["modelManifestName"] for e in results]
    assert names == sorted(names), f"entries not sorted by name: {names}"


def test_coverage_inactive_only_models_absent():
    """Models that have only INACTIVE rows must not appear in coverage."""
    models_with_inactive = _COV_MODELS + [
        {"modelManifestName": "MERIDIAN-DORMANT", "modelManifestVersion": "1",
         "status": "INACTIVE", "decoderManifestRef": "cms-fleet-v3"},
    ]
    results = coverage_by_model(_COV_CONTENT, models_with_inactive, _COV_MANIFESTS, _BASELINE)
    names = [e["modelManifestName"] for e in results]
    assert "MERIDIAN-DORMANT" not in names, (
        "INACTIVE-only model must be absent from coverage"
    )


def test_coverage_decoder_manifest_sync_id_set():
    """Every coverage entry must have a non-None decoderManifestSyncId."""
    results = coverage_by_model(_COV_CONTENT, _COV_MODELS, _COV_MANIFESTS, _BASELINE)
    for entry in results:
        assert entry.get("decoderManifestSyncId") is not None, (
            f"{entry['modelManifestName']}: decoderManifestSyncId not set"
        )


# ---------------------------------------------------------------------------
# MUST 5: no boto3 / AWS SDK imported in campaign_validation.py
# ---------------------------------------------------------------------------

def test_no_aws_import_in_campaign_validation():
    """campaign_validation.py must not import boto3 or any aws* top-level package."""
    _lambda_dir = os.path.dirname(os.path.abspath(__file__)).replace("tests", "lambda")
    path = os.path.join(_lambda_dir, "campaign_validation.py")
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = (alias.name or "").split(".")[0]
                assert top not in ("boto3", "botocore", "boto"), (
                    f"boto import found in campaign_validation.py: {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            assert top not in ("boto3", "botocore", "boto"), (
                f"boto import found in campaign_validation.py: from {node.module}"
            )


# ---------------------------------------------------------------------------
# Architect follow-up to T5.1a (2026-12-04): condition IDs come from the parser; a missing base fails closed
# ---------------------------------------------------------------------------


def test_coverage_compound_condition_second_signal_undecodable_on_windrose():
    """The second operand of an && condition counts: WINDROSE lacks 251, so its condition can't decode."""
    content = {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "signal(66) > 1 && signal(251) > 10",
            "minimumIntervalMs": 1000,
        },
        "signalsToCollect": [66],
    }
    results = coverage_by_model(content, _COV_MODELS, _COV_MANIFESTS, _BASELINE)
    by_name = {e["modelManifestName"]: e for e in results}
    assert by_name["MERIDIAN-WINDROSE"]["conditionDecodable"] is False
    assert by_name["MERIDIAN-WINDROSE"]["code"] == "CONDITION_SIGNAL_UNDECODABLE"
    assert by_name["MERIDIAN-AZIMUTH"]["conditionDecodable"] is True
    assert by_name["MERIDIAN-AZIMUTH"]["code"] is None


def test_coverage_without_baseline_snapshot_raises():
    """TRAILWIND falls back to the baseline; with no baseline snapshot passed, coverage refuses instead of dropping it."""
    manifests = {k: v for k, v in _COV_MANIFESTS.items() if k != _BASELINE}
    with pytest.raises(ValueError, match="no manifest for cms-fleet-v3"):
        coverage_by_model(_COV_CONTENT, _COV_MODELS, manifests, _BASELINE)

# ---------------------------------------------------------------------------
# W4: coverage_by_model must forward campaign_name to route_for_manifest so
#     store-and-forward content doesn't get PARTITION_NAME_INVALID on every model.
# ---------------------------------------------------------------------------

import copy as _copy
import json as _json
import os as _os
from unittest.mock import patch as _patch

_LAMBDA_DIR = _os.path.join(_os.path.dirname(os.path.abspath(__file__)), "..", "lambda")
_REPO_CFG_RAW = _json.load(open(_os.path.join(_LAMBDA_DIR, "fwe_agent.json"), encoding="utf-8"))

def _snf_cfg():
    """fwe_agent.json with store_and_forward feature enabled."""
    cfg = _copy.deepcopy(_REPO_CFG_RAW)
    cfg["features"]["store_and_forward"] = True
    return cfg

# Minimal valid S&F content: TIME_BASED with one dataPartition.
_SNF_CONTENT = {
    "collectionScheme": {
        "type": "TIME_BASED",
        "periodMs": 1000,
        "dataPartitions": [{
            "id": "part-1",
            "storageOptions": {
                "storageLocation": "loc_1",
                "maximumSize": {"unit": "MB", "value": 10},
                "minimumTimeToLive": {"unit": "HOURS", "value": 1},
            },
            "uploadOptions": {"expression": "signal(1) > 0"},
        }],
    },
    "signalsToCollect": [1],
}
# Models with only the two published manifests; trailwind absent → fewer baseline fallbacks to worry about
_SNF_MODELS = [
    {"modelManifestName": "MERIDIAN-AZIMUTH", "modelManifestVersion": "1",
     "status": "ACTIVE", "decoderManifestRef": "meridian-azimuth-v1"},
    {"modelManifestName": "MERIDIAN-WINDROSE", "modelManifestVersion": "1",
     "status": "ACTIVE", "decoderManifestRef": "meridian-windrose-v1"},
]
_SNF_MANIFESTS = {
    "cms-fleet-v3": _MANIFESTS["baseline"],
    "meridian-azimuth-v1": _MANIFESTS["azimuth"],
    "meridian-windrose-v1": _MANIFESTS["windrose"],
}


import campaign_validation as _cv  # noqa: E402


def test_coverage_snf_name_given_code_none():
    """MUST (W4): coverage_by_model with campaign_name gives code=None per model for valid S&F content.

    Mutant: name not passed to coverage (campaign_name dropped) → route_for_manifest uses None
    → validate_campaign_content gets None → PARTITION_NAME_INVALID → test MUST FAIL.
    """
    with _patch.object(_cv, "_AGENT_CFG", _snf_cfg()):
        results = coverage_by_model(
            _SNF_CONTENT, _SNF_MODELS, _SNF_MANIFESTS, _BASELINE, campaign_name="snf-test-cam"
        )
    codes = {e["modelManifestName"]: e["code"] for e in results}
    for model_name, code in codes.items():
        assert code is None, f"{model_name}: expected code=None with campaign_name, got {code!r}"


def test_coverage_snf_name_missing_partition_name_invalid():
    """MUST (W4): coverage_by_model WITHOUT campaign_name gives PARTITION_NAME_INVALID for S&F content.

    This is the before-fix behavior — proves the fix is load-bearing.
    Mutant: name IS passed to coverage → code=None → test MUST FAIL.
    """
    with _patch.object(_cv, "_AGENT_CFG", _snf_cfg()):
        results = coverage_by_model(
            _SNF_CONTENT, _SNF_MODELS, _SNF_MANIFESTS, _BASELINE
            # no campaign_name → None
        )
    codes = {e["modelManifestName"]: e["code"] for e in results}
    for model_name, code in codes.items():
        assert code == "PARTITION_NAME_INVALID", (
            f"{model_name}: expected PARTITION_NAME_INVALID without campaign_name, got {code!r}"
        )


# ---------------------------------------------------------------------------
# S5 parity: whitespace-only model name → "no model" (Java isBlank)
# ---------------------------------------------------------------------------
from campaign_validation import resolve_model_base  # noqa: E402


def test_resolve_model_base_whitespace_is_no_model():
    """MUST (S5): a whitespace-only model name must resolve as 'no model' (Java isBlank parity).

    Mutant: whitespace model name → 'unknown model   ' (old behaviour, not isBlank) → test MUST FAIL.
    """
    model_refs = {"MERIDIAN-AZIMUTH": "meridian-azimuth-v1"}
    published = {"meridian-azimuth-v1", _BASELINE}
    base, reason = resolve_model_base("   ", model_refs, published, _BASELINE)
    assert reason == "no model", f"whitespace model name should give 'no model', got {reason!r}"
    assert base == _BASELINE


# ---------------------------------------------------------------------------
# S5 parity: LEGACY_MANIFEST_ID reason sanitizes control chars (Java sanitize)
# ---------------------------------------------------------------------------


def test_legacy_manifest_id_reason_sanitizes_control_chars():
    """MUST (S5): LEGACY_MANIFEST_ID reason sanitizes control chars in the manifest ID value.

    Mutant: sanitize not applied → control chars appear verbatim in reason → test MUST FAIL.
    """
    dirty_id = "cms\x01fleet\x1fv1"  # two control chars
    row = {"decoderManifestId": dirty_id, "collectionScheme": {"type": "TIME_BASED", "periodMs": 1000},
           "signalsToCollect": []}
    result = route_for_manifest(row, _MANIFESTS["baseline"], baseline=_BASELINE)
    assert result["code"] == "LEGACY_MANIFEST_ID"
    # Sanitized form: \x01 → \u0001, \x1f → \u001f (lowercase, matching Java)
    assert "\\u0001" in result["reason"], f"\\x01 not sanitized: {result['reason']!r}"
    assert "\\u001f" in result["reason"], f"\\x1f not sanitized: {result['reason']!r}"
    assert "\x01" not in result["reason"], f"raw control char still in reason: {result['reason']!r}"
