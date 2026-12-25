# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Retired signal ID -> canonical ID for LKS ingest (spec 2026-12-07-vss-6-1-signal-alignment D10).

Cars on an old decoder manifest keep uploading a retired ID for up to 31 days. Ingest maps it to the canonical ID
so the value is stored under the canonical's item (``SIGNAL#<canonical>``) and the existing newer-``carTimeMs``
condition decides between a retired-ID and a canonical-ID sample for one car.

The map is loaded once from ``vss/retired-ids-6.1.json`` next to this file, a byte-equal copy of
``deployment/config/vss/retired-ids-6.1.json`` (``deployment/scripts/tests/test_vss_bundled_copies.py``), shipped
by ``deployment/stacks/lks_stack.py``'s asset bundler.

The mapping is gated (review g3d2 W1, decisions.md 2026-12-10 21:00Z): it applies only while env
``RETIRED_ID_REMAP`` is ``true`` (default off; ``lks_stack.py`` sets ``"false"`` until VSS 6.1 D7 step 3), so on
today's catalog ingest keeps every wire ID, as spec D7 step 2 says. While it is on, a block carrying more than one
wire ID of one canonical C (a retired ID and C itself, on an old manifest that decodes both) keeps one sample: the
one whose wire ID is C's decoder source in the new decoder seed (``DECODER_FROM[C]``, from ``vss/cleanup-6.1.json``'s
``decoder_from``: 243 <- 61, 257 <- 50), else C's own; see ``keep_wire_id``. So one car time never holds two values
for one ID.

Load failure -> empty (identity) map and an ERROR log, like ``FWTelemetryProcessor.RETIRED_TO_CANONICAL``
(identity + WARN). Failing closed would raise on every invocation and send all cars' LKS data through retries to
the DLQ over a file that only affects retired IDs; with the identity map such a sample is stored under its wire ID,
as before the mapping. That the bundled file loads is pinned by ``tests/test_retired_ids.py``.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Mapping

__all__ = ["RETIRED_TO_CANONICAL", "DECODER_FROM", "RESOURCE", "CLEANUP_RESOURCE", "REMAP_ENV", "load",
           "load_decoder_from", "remap_enabled", "canonical", "canonical_names", "keep_wire_id"]

logger = logging.getLogger(__name__)

RESOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vss", "retired-ids-6.1.json")
#: byte-equal copy of deployment/config/vss/cleanup-6.1.json; only ``decoder_from`` is read
CLEANUP_RESOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vss", "cleanup-6.1.json")
#: env flag; the mapping applies only when it is ``true`` (case-insensitive)
REMAP_ENV = "RETIRED_ID_REMAP"


def load(path: str) -> dict[int, int]:
    """Parse ``{"retired": {"<retired>": "<canonical>"}}``; never raises (bad or missing file -> ``{}``)."""
    try:
        with open(path, encoding="utf-8") as fh:
            retired = json.load(fh)["retired"]
        if not isinstance(retired, dict) or not retired:
            raise ValueError('no "retired" object')
        return {int(k): int(v) for k, v in retired.items()}
    except Exception as exc:  # noqa: BLE001 - identity fallback by design (see module docstring)
        logger.error("Failed to load %s: %s; retired-ID remap disabled (values keep their wire ID)",
                     os.path.basename(path), type(exc).__name__)
        return {}


def load_decoder_from(path: str) -> dict[int, int]:
    """Parse cleanup-6.1.json's ``{"decoder_from": {"<canonical>": "<retired source>"}}``; never raises (bad or
    missing file -> ``{}`` and an ERROR log: a both-present block then keeps the canonical's own sample)."""
    try:
        with open(path, encoding="utf-8") as fh:
            decoder_from = json.load(fh)["decoder_from"]
        if not isinstance(decoder_from, dict):
            raise ValueError('no "decoder_from" object')
        return {int(k): int(v) for k, v in decoder_from.items()}
    except Exception as exc:  # noqa: BLE001 - same fallback policy as load()
        logger.error("Failed to load %s: %s; decoder_from ignored (the canonical's own sample is kept)",
                     os.path.basename(path), type(exc).__name__)
        return {}


RETIRED_TO_CANONICAL: Mapping[int, int] = load(RESOURCE)
DECODER_FROM: Mapping[int, int] = load_decoder_from(CLEANUP_RESOURCE)


#: values seen in RETIRED_ID_REMAP that are neither true nor false (logged once each per container)
_INVALID_FLAG_VALUES_LOGGED: set[str] = set()


def remap_enabled() -> bool:
    """True when env ``RETIRED_ID_REMAP`` is ``true`` (case-insensitive, stripped). Read per call (Lambda env is
    fixed per container).

    ``false`` or empty/unset is off. Any other value (``1``, ``yes``, ``ture``) is treated as off and logged at
    ERROR, once per distinct value per container (security review g3d2 S4, matching the lake writer's ``optBool``,
    which refuses such a value). It does not raise: this runs per record in the Lambda hot path, and raising would
    send every car's LKS data through retries to the DLQ over a flag that only affects retired IDs (the module's
    load-failure policy above)."""
    raw = os.environ.get(REMAP_ENV, "")
    value = raw.strip().lower()
    if value == "true":
        return True
    if value not in ("", "false") and raw not in _INVALID_FLAG_VALUES_LOGGED:
        _INVALID_FLAG_VALUES_LOGGED.add(raw)
        logger.error("%s=%r is neither true nor false; retired-ID remap OFF (values keep their wire ID)",
                     REMAP_ENV, raw)
    return False


def canonical(signal_id: int) -> int:
    """The canonical ID for *signal_id* while the mapping is on; *signal_id* itself when it is not retired or the
    mapping is off."""
    if not remap_enabled():
        return signal_id
    return RETIRED_TO_CANONICAL.get(signal_id, signal_id)


def keep_wire_id(canonical_id: int, wire_ids) -> int:
    """Of the wire IDs in one block that map to *canonical_id*, the one whose sample is kept.

    C's decoder source in the new decoder seed (``DECODER_FROM[C]``, else C) when present; otherwise C when present
    (decoder_from's source is absent); otherwise the lowest retired wire ID (two retired IDs of one canonical and no
    canonical: neither is the new seed's source, so the choice only needs to be stable)."""
    ids = set(wire_ids)
    source = DECODER_FROM.get(canonical_id, canonical_id)
    if source in ids:
        return source
    if canonical_id in ids:
        return canonical_id
    return min(ids)


def canonical_names(names: Mapping[int, str]) -> Mapping[int, str]:
    """Give each canonical ID a name when only one of its retired IDs has one in *names*.

    A manifest snapshot of an old car may name only the retired ID; after the ID mapping its value is keyed by the
    canonical, so the canonical takes that name (lowest retired ID first when several share a canonical). A name
    the manifest already holds for the canonical is kept. Returns *names* itself when nothing is added, or when the
    mapping is off.
    """
    if not remap_enabled():
        return names
    added: dict[int, str] = {}
    for retired_id in sorted(RETIRED_TO_CANONICAL):
        canon = RETIRED_TO_CANONICAL[retired_id]
        if canon not in names and canon not in added and retired_id in names:
            added[canon] = names[retired_id]
    if not added:
        return names
    return {**names, **added}
