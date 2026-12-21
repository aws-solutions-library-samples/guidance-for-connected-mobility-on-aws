# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Per-model decoder manifest content helper.

Spec: .kiro/specs/2026-12-01-fwe-per-model-manifests § D4
      .kiro/specs/2026-12-07-retire-cms-fleet-model § D4 (T2.1: baseline entry removed)

PUBLIC API
----------
  load_config(path=None) -> dict
      Load and validate fwe_model_manifests.yaml.  Pass an explicit path for
      testing; defaults to the repo copy.

  signal_set(model, catalog, candidate_rows, config) -> (kept_rows, drops)
      Compute which candidate SIGNAL_DECODER# rows belong in a given model's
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


from deployment.scripts._lib import obd_block as _obd_block  # noqa: E402

# ---------------------------------------------------------------------------
# OBD powertrain filter (VSS 6.1 spec D9 "Powertrain filter"): an OBD_SIGNAL
# row is kept iff the default OBD block's row with its signalId lists the
# model's powertrain.  The block is loaded and validated once, on first use.
# ---------------------------------------------------------------------------
_OBD_NOT_IN_BLOCK = "OBD signal not in the default block"
_obd_powertrains_cache: Dict[int, frozenset] | None = None


def _obd_powertrains_by_id() -> Dict[int, frozenset]:
    """{block signalId: powertrains that keep it}, from the shipped default block."""
    global _obd_powertrains_cache
    if _obd_powertrains_cache is None:
        block = _obd_block.load_block()
        _obd_powertrains_cache = {
            int(s["signalId"]): frozenset(s["powertrains"]) for s in block["signals"]
        }
    return _obd_powertrains_cache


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
        # 'baseline' key is no longer supported (spec 2026-12-07-retire-cms-fleet-model D4).
        if "baseline" in spec:
            raise ValueError(
                f"Model {model_name!r} has a 'baseline' key; "
                "entries must have 'powertrain' and 'decoderManifestRef' instead"
            )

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
    candidate_rows: list,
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
    candidate_rows:
        Candidate SIGNAL_DECODER# rows for all models, built from the
        checked-in DBC and seeders (see ``_lib/decoder_rows.candidate_rows``).
        Only ``SIGNAL_DECODER#`` sk rows (CAN and CUSTOM_DECODING types) are
        considered; the ``CURRENT_BUILD`` header row is ignored.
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

    # Filter to SIGNAL_DECODER# rows only (skips CURRENT_BUILD and metadata rows).
    signal_rows = [
        r for r in candidate_rows if r.get("sk", "").startswith("SIGNAL_DECODER#")
    ]

    # Build catalog lookup: int(signal_id) → signal_group. DynamoDB returns signal_id as a Number (Decimal through the
    # boto3 deserializer) while fixtures and dumps may hold str or int, so key by int (found by the LIVE test).
    # An ID's group is its primary row's: since spec 2026-12-07-vss-6-1-signal-alignment D10 an alias row (a retired
    # ID merged into its canonical) carries the canonical's ID under its own, often different, group, and a dict
    # built over every row would let scan order pick the group.
    id_to_group: Dict[int, str] = {
        int(item["signal_id"]): item["signal_group"]
        for item in catalog
        if "signal_id" in item and "signal_group" in item and not item.get("alias_of_signal_id")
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
                "that has no row in candidate rows (typo?)"
            )
    for sig_id in drop_set:
        if sig_id not in baseline_signal_ids:
            raise ValueError(
                f"Model {model!r} dropSignals contains ID {sig_id} "
                "that has no row in candidate rows (typo?)"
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

        # 3b. OBD powertrain filter from the default OBD block (spec D9).
        # OBD rows have no catalog signal_group for the powertrain profiles, so they are
        # decided here: kept iff the block row with this ID lists the model's powertrain.
        # An ID the block doesn't have is never kept.
        if row.get("signalDecoderType") == "OBD_SIGNAL":
            block_pts = _obd_powertrains_by_id().get(sig_id)
            if block_pts is None:
                drops[sig_id] = _OBD_NOT_IN_BLOCK
            elif powertrain in block_pts:
                kept_rows.append(row)
            else:
                drops[sig_id] = f"OBD signal not kept for {powertrain} in the default block"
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
