# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Per-model decoder manifest content helper.

Spec: .kiro/specs/2026-12-01-fwe-per-model-manifests § D4

PUBLIC API
----------
  load_config(path=None) -> dict
      Load and validate fwe_model_manifests.yaml.  Pass an explicit path for
      testing; defaults to the repo copy.

  signal_set(model, catalog, baseline_rows, config) -> (kept_rows, drops)
      Compute which baseline SIGNAL_DECODER# rows belong in a given model's
      decoder manifest.
"""
from __future__ import annotations

import os
from typing import Dict, List, Set, Tuple

import yaml  # PyYAML — available in the deployment venv

# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_DEFAULT_CONFIG = os.path.join(
    os.path.dirname(__file__), "..", "config", "fwe_model_manifests.yaml"
)

# ---------------------------------------------------------------------------
# Lazy import of powertrain_profiles (needs REPO_ROOT on sys.path).
# ---------------------------------------------------------------------------
import sys as _sys

if _REPO_ROOT not in _sys.path:
    _sys.path.insert(0, _REPO_ROOT)

from deployment.scripts.powertrain_profiles import (  # noqa: E402
    VALID_POWERTRAIN_CLASSES,
    get_profile,
)
from services.simulation.signal_attribution import (  # noqa: E402
    normalise_signal_group,
)


# ---------------------------------------------------------------------------
# T3.1: OBD PID signal IDs for EV powertrain.
# EV vehicles only answer PIDs 0x0D (Speed), 0x42 (ControlModuleVoltage),
# 0x46 (AmbientAirTemperature), 0x5B (HybridBatteryRemaining).
# Signal ID = 1000 + PID (from seed_edge_interface_signals._OBD_PIDS).
# ---------------------------------------------------------------------------
_EV_OBD_SIGNAL_IDS: frozenset = frozenset({1013, 1066, 1070, 1091})


# ---------------------------------------------------------------------------
# load_config
# ---------------------------------------------------------------------------

def load_config(path: str | None = None) -> dict:
    """Load and validate fwe_model_manifests.yaml.

    Parameters
    ----------
    path:
        Explicit path for testing.  ``None`` uses the repo copy at
        ``deployment/config/fwe_model_manifests.yaml``.

    Returns
    -------
    dict
        Parsed YAML document.

    Raises
    ------
    ValueError
        If validation fails: unknown powertrain, non-integer signal IDs,
        overlapping keep/drop sets, or a model missing ``decoderManifestRef``.
    """
    cfg_path = path or _DEFAULT_CONFIG
    with open(cfg_path, "r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)

    models: dict = cfg.get("models", {})
    for model_name, spec in models.items():
        if spec.get("baseline"):
            # Baseline model: only decoderManifestRef required.
            if "decoderManifestRef" not in spec:
                raise ValueError(
                    f"Model {model_name!r} has no 'decoderManifestRef'"
                )
            continue

        # powertrain must be one of the four valid classes
        pt = spec.get("powertrain")
        if pt not in VALID_POWERTRAIN_CLASSES:
            raise ValueError(
                f"Model {model_name!r} has unknown powertrain {pt!r}; "
                f"valid: {sorted(VALID_POWERTRAIN_CLASSES)}"
            )

        # decoderManifestRef required
        if "decoderManifestRef" not in spec:
            raise ValueError(
                f"Model {model_name!r} has no 'decoderManifestRef'"
            )

        # keepSignals and dropSignals must be lists of ints
        keep: list = spec.get("keepSignals", [])
        drop: list = spec.get("dropSignals", [])
        for sig in keep:
            if not isinstance(sig, int):
                raise ValueError(
                    f"Model {model_name!r} keepSignals contains non-int: {sig!r}"
                )
        for sig in drop:
            if not isinstance(sig, int):
                raise ValueError(
                    f"Model {model_name!r} dropSignals contains non-int: {sig!r}"
                )

        # keep ∩ drop must be empty
        overlap = set(keep) & set(drop)
        if overlap:
            raise ValueError(
                f"Model {model_name!r} has signals in both keepSignals and "
                f"dropSignals: {sorted(overlap)}"
            )

    return cfg


# ---------------------------------------------------------------------------
# signal_set
# ---------------------------------------------------------------------------

def signal_set(
    model: str,
    catalog: list,
    baseline_rows: list,
    config: dict,
) -> Tuple[List[dict], Dict[int, str]]:
    """Compute the signal set for a model's decoder manifest.

    Parameters
    ----------
    model:
        Model manifest name, e.g. ``"MERIDIAN-AZIMUTH"``.
    catalog:
        Signal catalog rows.  Each item may have ``signal_id`` and
        ``signal_group``.  Items without ``signal_id`` are skipped.
    baseline_rows:
        All items from the baseline decoder manifest, including the
        ``CURRENT_BUILD`` header row.  Only ``SIGNAL_DECODER#`` sk rows
        (CAN and CUSTOM_DECODING types) are considered.
    config:
        Parsed config from :func:`load_config`.

    Returns
    -------
    kept_rows : list[dict]
        The input row dicts (unchanged objects) that belong in the manifest.
    drops : dict[int, str]
        Mapping of dropped signal ID (int) to reason string.

    Raises
    ------
    ValueError
        If *model* is not in the config.
    """
    models: dict = config.get("models", {})
    if model not in models:
        raise ValueError(f"Unknown model {model!r}; known: {sorted(models)}")

    spec = models[model]

    # Baseline model keeps every SIGNAL_DECODER# row.
    signal_rows = [
        r for r in baseline_rows if r.get("sk", "").startswith("SIGNAL_DECODER#")
    ]
    if spec.get("baseline"):
        return list(signal_rows), {}

    # Build catalog lookup: int(signal_id) → signal_group. DynamoDB returns signal_id as a Number (Decimal through the
    # boto3 deserializer) while fixtures and dumps may hold str or int, so key by int (found by the LIVE test).
    id_to_group: Dict[int, str] = {
        int(item["signal_id"]): item["signal_group"]
        for item in catalog
        if "signal_id" in item and "signal_group" in item
    }

    # Expand alwaysKeep ranges into a set of ints.
    always_set: Set[int] = set()
    for start, end in config.get("alwaysKeep", {}).get("ranges", []):
        always_set.update(range(start, end + 1))

    keep_set: Set[int] = set(spec.get("keepSignals", []))
    drop_set: Set[int] = set(spec.get("dropSignals", []))
    powertrain: str = spec["powertrain"]
    profile_groups: Set[str] = set(get_profile(powertrain).signal_groups)

    # Validate that every explicit keepSignals / dropSignals ID exists in the
    # baseline; a typo is otherwise a silent no-op.
    baseline_signal_ids: Set[int] = {
        int(r["signalId"]) for r in signal_rows if "signalId" in r
    }
    for sig_id in keep_set:
        if sig_id not in baseline_signal_ids:
            raise ValueError(
                f"Model {model!r} keepSignals contains ID {sig_id} "
                "that has no row in baseline_rows (typo?)"
            )
    for sig_id in drop_set:
        if sig_id not in baseline_signal_ids:
            raise ValueError(
                f"Model {model!r} dropSignals contains ID {sig_id} "
                "that has no row in baseline_rows (typo?)"
            )

    kept_rows: List[dict] = []
    drops: Dict[int, str] = {}

    for row in signal_rows:
        sig_id = int(row["signalId"])

        # 1. Explicit keepSignals override — always kept.
        if sig_id in keep_set:
            kept_rows.append(row)
            continue

        # 2. Explicit dropSignals override — beats alwaysKeep.
        if sig_id in drop_set:
            drops[sig_id] = "dropSignals"
            continue

        # 3. alwaysKeep range — kept regardless of group.
        if sig_id in always_set:
            kept_rows.append(row)
            continue

        # 3b. T3.1: OBD-PID filtering by powertrain.
        # OBD rows don't have a matching catalog signal_group for the standard powertrain
        # profiles, so they would fall through to "no catalog signal_group" without this check.
        # EV: keep only PIDs 0x0D/0x42/0x46/0x5B (signalId - 1000 = PID).
        # HYBRID / ICE: keep all OBD PIDs.
        if row.get("signalDecoderType") == "OBD_SIGNAL":
            if powertrain == "EV" and sig_id not in _EV_OBD_SIGNAL_IDS:
                drops[sig_id] = "OBD PID not in EV profile"
            else:
                kept_rows.append(row)
            continue

        # 4. Group-based decision.
        raw_group = id_to_group.get(sig_id)
        if raw_group is None:
            drops[sig_id] = "no catalog signal_group"
            continue

        norm = normalise_signal_group(raw_group)
        if norm in profile_groups:
            kept_rows.append(row)
        else:
            drops[sig_id] = f"group {norm} not in {powertrain}"

    return kept_rows, drops
