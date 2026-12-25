# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Validates campaign content against D5/D9 of specs stage-1 and 2026-12-02-fwe-campaign-expressiveness.

``parse_condition(expr)``
    Thin wrapper kept for backward compatibility; returns ``(signal_id, op, value)``
    for simple ``signal(<id>) <op> <number>`` conditions or raises ``ConditionError``.

``validate_campaign_content(content, *, catalog_signal_ids, manifest_signal_ids,
                             string_signal_ids=frozenset(), features=None, campaign_name=None)``
    Returns a ``ValidationResult`` with errors, undecodable_signals, duplicate_signals,
    and normalized content.

    ``features=None`` reads features and store_and_forward caps from fwe_agent.json.
    ``campaign_name`` is the S&F campaign name (keyword only; not a content key).

``ConditionError``
    Re-exported from condition_grammar (same class).

Stdlib only, no I/O at import.
"""
from __future__ import annotations

import copy
import json as _json
import os as _os
import re
from decimal import Decimal
from typing import NamedTuple

# Re-export ConditionError from condition_grammar so existing imports keep working.
from condition_grammar import ConditionError, parse_condition_tree  # noqa: F401

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_SIGNAL_ID_MAX: int = 2 ** 31 - 1  # max signed 32-bit integer

# OBD signal-ID ranges, inclusive (spec 2026-12-07-vss-6-1-signal-alignment § D9, the default
# block deployment/config/obd/obd_default_block.json and OBD_ID_RANGES in
# deployment/scripts/_lib/obd_block.py). 1000-1255 is 1000 + PID; 2000-6095 holds the block's
# other OBD signals. Defined here because this Lambda doesn't ship deployment/scripts/_lib.
_OBD_ID_RANGES: tuple = ((1000, 1255), (2000, 6095))
_SOMEIP_SIGNAL_MIN: int = 1300  # SOME/IP example-interface signals
_SOMEIP_SIGNAL_MAX: int = 1346


def _is_obd_signal(signal_id: int) -> bool:
    """True when ``signal_id`` falls in an OBD range (needs feature ``obd_pids``)."""
    return any(lo <= signal_id <= hi for lo, hi in _OBD_ID_RANGES)


# Signals no campaign may collect or name in any condition yet (fail closed), with the reason.
# 4464 is Vehicle.CMS.OBD.HybridEvCurrent (OBD PID 0x9A, deployment/config/obd/obd_default_block.json).
# VSS 6.1 says battery current is positive when charging; the sign of PID 0x9A's current bytes
# isn't settled (VSS spec decisions
# "2026-12-15 13:29Z", PO answer Q2 in prompt 311). Remove the entry once the sign is settled from
# the SAE J1979-DA text or a real-EV capture. Must equal CampaignSchemeValidator.HELD_SIGNALS.
HELD_SIGNALS: dict = {
    4464: "OBD PID 0x9A traction battery current; its sign convention is not settled",
}

# FWE proto names inside collectionScheme → OPTION_RENAMED
_SCHEME_RENAMED_OPTIONS: frozenset = frozenset({
    "sampleBufferSize", "minimumSamplePeriodMs", "afterDurationMs",
    "includeActiveDtcs", "persistAllCollectedData", "compressCollectedData",
    "storeAndForwardConfiguration",
})

# FleetWise D4 names at content top level → OPTION_PLACEMENT
_TOP_LEVEL_PLACEMENT_OPTIONS: frozenset = frozenset({
    "maxSampleCount", "minimumSamplingIntervalMs", "postTriggerCollectionDuration",
    "spoolingMode", "compression", "diagnosticsMode", "dataPartitions",
    "signalOptions", "priority",
})

# Truly unsupported keys → FWE_OPTION_UNSUPPORTED both at content level and inside collectionScheme.
# Must equal the vector file's ``fweOptionKeys`` list (test_fwe_option_keys_all_in_module_set).
_SCHEME_FWE_OPTIONS: frozenset = frozenset({
    "conditionLanguageVersion", "dataDestinationConfigs", "fixedWindowPeriodMs",
    "s3UploadMetadata", "dataExtraDimensions",
})

# Top-level content keys that are always allowed.
_ALLOWED_CONTENT_KEYS: frozenset = frozenset({"collectionScheme", "signalsToCollect", "signalsToFetch"})

# Allowed scheme keys per type (option keys added in 2a).
_ALLOWED_SCHEME_KEYS: dict = {
    "TIME_BASED": frozenset({
        "type", "periodMs",
        # D4 options (both types)
        "signalOptions", "spoolingMode", "compression", "priority", "diagnosticsMode",
        "dataPartitions",
        # postTriggerCollectionDuration is listed here so it doesn't fall through to
        # SCHEME_FIELD_UNKNOWN; a separate check emits OPTION_NOT_FOR_TIME_BASED.
        "postTriggerCollectionDuration",
    }),
    "CONDITION_BASED": frozenset({
        "type", "conditionExpression", "triggerMode", "minimumIntervalMs",
        # D4 options (condition-specific and both)
        "postTriggerCollectionDuration",
        "signalOptions", "spoolingMode", "compression", "priority", "diagnosticsMode",
        "dataPartitions",
    }),
}

# Defaults for CONDITION_BASED fields when absent.
_CONDITION_DEFAULTS: dict = {
    "minimumIntervalMs": 1000,
    "triggerMode": "RISING_EDGE",
}

_PERIOD_MIN = 1_000
_PERIOD_MAX = 86_400_000
_MIN_INTERVAL_MIN = 0
_MIN_INTERVAL_MAX = 4_294_967_295  # uint32 max
_INT64_MAX = 2 ** 63 - 1  # the builder reads fetch frequency/count with Long.parseLong

# signalsToFetch entry allowed keys and required subset.
_FETCH_ENTRY_ALLOWED_KEYS: frozenset = frozenset({
    "signalId", "functionName", "params", "executionFrequencyMs", "maxExecutionCount",
    "conditionBased",  # stage 4: condition-based fetch
})

# conditionBased sub-object allowed keys.
_CONDITION_BASED_ALLOWED_KEYS: frozenset = frozenset({"conditionExpression", "triggerMode"})

# Max length for a fetch condition expression (spec F7).
_FETCH_COND_EXPR_MAX: int = 400

# Signal-option entry allowed keys and FWE proto renamed keys.
_SIGNAL_OPT_KNOWN_KEYS: frozenset = frozenset({
    "maxSampleCount", "minimumSamplingIntervalMs", "dataPartitionId",
})
_SIGNAL_OPT_RENAMED_KEYS: frozenset = frozenset({
    "sampleBufferSize", "minimumSamplePeriodMs",
})
_SIZE_UNIT_BYTES: dict = {"MB": 1_048_576, "GB": 1_073_741_824}
_TTL_UNIT_SECONDS: dict = {"HOURS": 3_600, "DAYS": 86_400, "WEEKS": 604_800}
_UINT32_MAX: int = 2 ** 32  # exclusive bound for bytes and seconds

# ---------------------------------------------------------------------------
# Agent config (lazy load — no I/O at import)
# ---------------------------------------------------------------------------

_AGENT_CFG: dict | None = None


def _agent_config() -> dict:
    """Return the parsed fwe_agent.json (cached after first call)."""
    global _AGENT_CFG
    if _AGENT_CFG is None:
        _here = _os.path.dirname(_os.path.abspath(__file__))
        with open(_os.path.join(_here, "fwe_agent.json"), encoding="utf-8") as _f:
            _AGENT_CFG = _json.load(_f)
    return _AGENT_CFG


def snf_scheme_bytes(scheme: object) -> int:
    """Total ``dataPartitions[].storageOptions.maximumSize`` of a collectionScheme, in bytes (spec D11).

    0 for a scheme without partitions.  Also reads stored rows (DynamoDB Decimals), which passed validation when written,
    so an entry it can't read counts 0 instead of raising.  New content is validated before the API calls this.
    """
    if not isinstance(scheme, dict) or not isinstance(scheme.get("dataPartitions"), list):
        return 0
    total = 0
    for part in scheme["dataPartitions"]:
        storage = part.get("storageOptions") if isinstance(part, dict) else None
        size = storage.get("maximumSize") if isinstance(storage, dict) else None
        if not isinstance(size, dict) or size.get("unit") not in _SIZE_UNIT_BYTES:
            continue
        if not _is_integer_value(size.get("value")) or int(size["value"]) <= 0:
            continue
        total += int(size["value"]) * _SIZE_UNIT_BYTES[size["unit"]]
    return total


_PROFILES_CFG: dict | None = None


def sample_buffer_cap() -> int:
    """The CMS per-signal ``maxSampleCount`` cap: ``limits.cms_sample_buffer_cap`` in ``fwe_collection_profiles.json``
    (generated from ``deployment/config/fwe_collection_profiles.yaml``; the estimator reads the same file).  The Java
    validator gets the same value as the ``fwe.sample_buffer_cap`` application property (2b spec D7)."""
    global _PROFILES_CFG
    if _PROFILES_CFG is None:
        _here = _os.path.dirname(_os.path.abspath(__file__))
        with open(_os.path.join(_here, "fwe_collection_profiles.json"), encoding="utf-8") as _f:
            _PROFILES_CFG = _json.load(_f)
    return int(_PROFILES_CFG["limits"]["cms_sample_buffer_cap"])


def max_car_bytes() -> int:
    """The per-car store-and-forward cap from ``fwe_agent.json`` (``store_and_forward.max_car_bytes``)."""
    return int(_agent_config()["store_and_forward"]["max_car_bytes"])


# ---------------------------------------------------------------------------
# parse_condition  — thin wrapper kept for callers (test_campaign_validation.py)
# ---------------------------------------------------------------------------

def parse_condition(expr: str) -> tuple:
    """Thin backward-compat wrapper around parse_condition_tree.

    Returns ``(signal_id, op, value)`` for simple ``signal(<id>) <op> <number>``
    conditions.  Raises ``ConditionError`` for all other inputs.
    """
    tree, _depth, _sigs, _wins = parse_condition_tree(
        expr,
        manifest_signal_ids=frozenset(),
        string_signal_ids=frozenset(),
    )
    # Extract simple cmp: signal(N) op number
    if (
        isinstance(tree, dict)
        and set(tree.keys()) == {"cmp", "left", "right"}
        and isinstance(tree.get("left"), dict)
        and "signal" in tree["left"]
        and isinstance(tree.get("right"), dict)
        and "const" in tree["right"]
    ):
        return int(tree["left"]["signal"]), tree["cmp"], float(tree["right"]["const"])
    raise ConditionError(
        "CONDITION_COMPOUND",
        "conditionExpression: compound conditions cannot be expressed as a simple triple",
    )


# ---------------------------------------------------------------------------
# ValidationResult
# ---------------------------------------------------------------------------

class ValidationResult(NamedTuple):
    """Return value of validate_campaign_content."""

    errors: list            # list of (code: str, message: str); empty on success
    undecodable_signals: list  # sorted list of int IDs in catalog but not manifest
    normalized: dict        # deep copy of content with defaults filled in
    duplicate_signals: list  # sorted list of int IDs that appeared more than once (warnings)
    warnings: list          # list of (code: str, message: str); non-fatal (stage 4)


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _is_integer_value(v: object) -> bool:
    """True when v is an integer-valued number, but not a bool."""
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return True
    if isinstance(v, float):
        return v.is_integer()
    if isinstance(v, Decimal):
        return v.is_finite() and v == v.to_integral_value()
    return False


def _tree_has_custom_functions(tree: object) -> bool:
    """Return True if the tree contains any custom function (fn or mret) node.

    A python node is gated by its own feature (python_custom_functions), so it
    doesn't count here, but a math function or mret inside its args does.
    """
    if isinstance(tree, dict):
        if "fn" in tree or "mret" in tree:
            return True
        if "python" in tree:
            return any(_tree_has_custom_functions(a) for a in tree["python"]["args"])
        return any(_tree_has_custom_functions(v) for v in tree.values())
    if isinstance(tree, list):
        return any(_tree_has_custom_functions(item) for item in tree)
    return False


def _tree_has_python(tree: object) -> bool:
    """Return True if the tree contains any custom_function('python', ...) node."""
    if isinstance(tree, dict):
        if "python" in tree:
            return True
        return any(_tree_has_python(v) for v in tree.values())
    if isinstance(tree, list):
        return any(_tree_has_python(item) for item in tree)
    return False


def _python_refused(features: dict, tree: object) -> bool:
    """True when *tree* uses a python custom function and the feature is off (spec p481 D4)."""
    return features.get("python_custom_functions") is not True and _tree_has_python(tree)


def _tree_has_mret(tree: object) -> bool:
    """Return True if the tree contains any multi_rising_edge_trigger (mret) node.

    Refused in fetch conditions (spec F4): fetch conditions evaluate only on input changes,
    so the implicit re-fire semantics of mret don't apply there.
    """
    if isinstance(tree, dict):
        if "mret" in tree:
            return True
        return any(_tree_has_mret(v) for v in tree.values())
    if isinstance(tree, list):
        return any(_tree_has_mret(item) for item in tree)
    return False


def _ids_named_outside_collect(content: object) -> frozenset:
    """Signal IDs named by ``collectionScheme.signalOptions`` keys or ``signalsToFetch[].signalId``
    (best effort; malformed entries are reported by their own checks)."""
    out: set = set()
    if not isinstance(content, dict):
        return frozenset()
    scheme = content.get("collectionScheme")
    opts = scheme.get("signalOptions") if isinstance(scheme, dict) else None
    if isinstance(opts, dict):
        for k in opts:
            try:
                out.add(int(str(k)))
            except ValueError:
                pass
    fetch = content.get("signalsToFetch")
    if isinstance(fetch, (list, tuple)):
        for e in fetch:
            sid = e.get("signalId") if isinstance(e, dict) else None
            if _is_integer_value(sid):
                out.add(int(sid))
    return frozenset(out)


def _condition_ids_anywhere(node: object, out: set) -> None:
    """Add every signal ID that any ``conditionExpression`` or ``expression`` string under ``node`` names
    (collection, fetch and upload conditions), using the real parser. Unparsable expressions are skipped:
    their own checks refuse them."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k in ("conditionExpression", "expression") and isinstance(v, str):
                try:
                    _t, _d, ids, _w = parse_condition_tree(
                        v, manifest_signal_ids=frozenset(), string_signal_ids=frozenset())
                    out.update(int(i) for i in ids)
                except ConditionError:
                    pass
            else:
                _condition_ids_anywhere(v, out)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _condition_ids_anywhere(item, out)


def _python_refs_in_tree(tree: object, out: list) -> None:
    if isinstance(tree, dict):
        if "python" in tree:
            py = tree["python"]
            ref = (py["s3Prefix"], py["module"])
            if ref not in out:
                out.append(ref)
            _python_refs_in_tree(py["args"], out)
            return
        for v in tree.values():
            _python_refs_in_tree(v, out)
    elif isinstance(tree, list):
        for item in tree:
            _python_refs_in_tree(item, out)


def _python_refs_anywhere(node: object, out: list) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if k in ("conditionExpression", "expression") and isinstance(v, str):
                try:
                    tree, _d, _ids, _w = parse_condition_tree(
                        v, manifest_signal_ids=frozenset(), string_signal_ids=frozenset())
                except ConditionError:
                    continue
                _python_refs_in_tree(tree, out)
            else:
                _python_refs_anywhere(v, out)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _python_refs_anywhere(item, out)


def python_script_refs(content: dict) -> list:
    """``(s3Prefix, module)`` pairs of every custom_function('python', ...) in the content's
    collection, upload and fetch conditions: deduplicated, in first-seen order (spec p481 D5).

    Expressions that don't parse contribute nothing (their own checks refuse them).
    """
    out: list = []
    _python_refs_anywhere(content, out)
    return out


def _held_signal_errors(content: dict, norm_sigs: list) -> list:
    """``SIGNAL_HELD`` errors for each ``HELD_SIGNALS`` ID the content names anywhere: signalsToCollect (as
    written and after retired-ID conversion), signalOptions keys, signalsToFetch signal IDs, and every
    condition expression."""
    named: set = set(norm_sigs) | set(_ids_named_outside_collect(content))
    raw = content.get("signalsToCollect")
    if isinstance(raw, (list, tuple)):
        named.update(int(s) for s in raw if _is_integer_value(s))
    _condition_ids_anywhere(content, named)
    return [
        ("SIGNAL_HELD", f"signal {sid} is on hold ({HELD_SIGNALS[sid]}): remove it from signalsToCollect, "
                        "signalOptions, signalsToFetch and every condition")
        for sid in sorted(named & HELD_SIGNALS.keys())
    ]


def _validate_signals(
    signals_raw: object,
    catalog: frozenset,
    manifest: frozenset,
    errors: list,
    retired: dict | None = None,
    pinned: frozenset = frozenset(),
) -> tuple:
    """Validate signalsToCollect.

    ``retired`` (VSS 6.1 spec D10, prompt 263): retired ID -> canonical ID. When given, a
    retired ID becomes its canonical if the manifest decodes the canonical and not the retired
    ID (the campaign-sync processor's rule, ``CampaignSchemeValidator.convertRetired``).
    Duplicates are counted as written, so a retired ID next to its own canonical is merged,
    not a duplicate. ``None`` keeps every ID as written. ``pinned``: IDs a ``signalOptions`` key or
    a ``signalsToFetch`` ``signalId`` names; they stay as written, because those checks match
    against the collected set (review p263 c1 W1). Condition expressions are not converted.

    Returns ``(undecodable, duplicates, normalized_signals)`` where:
    - ``undecodable``: sorted list of signal IDs in catalog but not manifest.
    - ``duplicates``: sorted list of IDs that appeared more than once (warnings).
    - ``normalized_signals``: deduplicated list in first-occurrence order.
    """
    if signals_raw is not None and not isinstance(signals_raw, (list, tuple)):
        errors.append(("SIGNAL_NOT_INTEGER", "signalsToCollect must be a list of integers"))
        return [], [], []
    if not signals_raw:
        errors.append(("SIGNALS_EMPTY", "signalsToCollect must be a non-empty list of integers"))
        return [], [], []

    undecodable: list = []
    seen: set = set()
    raw_seen: set = set()
    seen_order: list = []
    dup_set: set = set()

    for sig in signals_raw:
        if not _is_integer_value(sig):
            errors.append(("SIGNAL_NOT_INTEGER", f"signalsToCollect: {repr(sig)[:64]} is not an integer"))
            continue

        sig_int: int = int(sig)
        if sig_int < 1 or sig_int > _SIGNAL_ID_MAX:
            errors.append(("SIGNAL_ID_RANGE", f"signalsToCollect: signal ID {sig_int} out of range"))
            continue
        if sig_int in raw_seen:
            dup_set.add(sig_int)
            continue
        raw_seen.add(sig_int)
        canon = (retired or {}).get(sig_int)
        if (canon is not None and sig_int not in pinned
                and sig_int not in manifest and canon in manifest):
            sig_int = canon
        if sig_int in seen:
            continue
        seen.add(sig_int)
        seen_order.append(sig_int)

        in_catalog = sig_int in catalog
        in_manifest = sig_int in manifest
        if not in_catalog and not in_manifest:
            errors.append(("SIGNAL_UNKNOWN", f"signalsToCollect: signal {sig_int} is not in the catalog"))
        elif in_catalog and not in_manifest:
            undecodable.append(sig_int)

    return sorted(undecodable), sorted(dup_set), seen_order



def _validate_dtc_query_params(params: list, entry_idx: int, errors: list) -> None:
    """Validate DTC_QUERY params (spec F2).  Appends FETCH_PARAMS_INVALID entries to errors.

    Rules: 3–5 values: [target int (-1 or 0..0xFFFFFFFF), sub-function 2|4|6,
    status mask (-1 or 1..0xFE), optional DTC string, optional record number int 0..0xFF].
    Bool and string values are refused for numeric fields.
    """
    n = len(params)
    if n < 3 or n > 5:
        errors.append((
            "FETCH_PARAMS_INVALID",
            f"signalsToFetch[{entry_idx}]: DTC_QUERY requires 3 to 5 params, got {n}",
        ))
        return

    # param[0]: target ECU address — integer (-1 or 0..0xFFFFFFFF), not bool, not string
    p0 = params[0]
    if isinstance(p0, bool) or not isinstance(p0, (int, float, Decimal)) or not _is_integer_value(p0):
        errors.append((
            "FETCH_PARAMS_INVALID",
            f"signalsToFetch[{entry_idx}]: params[0] target must be an integer (-1 or 0..0xFFFFFFFF)",
        ))
    else:
        v0 = int(p0)
        if v0 != -1 and not (0 <= v0 <= 0xFFFFFFFF):
            errors.append((
                "FETCH_PARAMS_INVALID",
                f"signalsToFetch[{entry_idx}]: params[0] target {v0} out of range (-1 or 0..0xFFFFFFFF)",
            ))

    # param[1]: sub-function — must be integer 2, 4, or 6
    p1 = params[1]
    if isinstance(p1, bool) or not isinstance(p1, (int, float, Decimal)) or not _is_integer_value(p1):
        errors.append((
            "FETCH_PARAMS_INVALID",
            f"signalsToFetch[{entry_idx}]: params[1] sub-function must be an integer (2, 4, or 6)",
        ))
    else:
        v1 = int(p1)
        if v1 not in (2, 4, 6):
            errors.append((
                "FETCH_PARAMS_INVALID",
                f"signalsToFetch[{entry_idx}]: params[1] sub-function {v1} must be 2, 4, or 6",
            ))

    # param[2]: status mask — integer (-1 or 1..0xFE), not 0, not 0xFF
    p2 = params[2]
    if isinstance(p2, bool) or not isinstance(p2, (int, float, Decimal)) or not _is_integer_value(p2):
        errors.append((
            "FETCH_PARAMS_INVALID",
            f"signalsToFetch[{entry_idx}]: params[2] status mask must be an integer (-1 or 1..0xFE)",
        ))
    else:
        v2 = int(p2)
        if v2 != -1 and not (1 <= v2 <= 0xFE):
            errors.append((
                "FETCH_PARAMS_INVALID",
                f"signalsToFetch[{entry_idx}]: params[2] status mask {v2} out of range (-1 or 1..0xFE)",
            ))

    # param[3] (optional): DTC string — must be a string
    if n >= 4:
        p3 = params[3]
        if not isinstance(p3, str):
            errors.append((
                "FETCH_PARAMS_INVALID",
                f"signalsToFetch[{entry_idx}]: params[3] DTC string must be a string",
            ))

    # param[4] (optional): record number — integer 0..0xFF
    if n >= 5:
        p4 = params[4]
        if isinstance(p4, bool) or not isinstance(p4, (int, float, Decimal)) or not _is_integer_value(p4):
            errors.append((
                "FETCH_PARAMS_INVALID",
                f"signalsToFetch[{entry_idx}]: params[4] record number must be an integer (0..0xFF)",
            ))
        else:
            v4 = int(p4)
            if not (0 <= v4 <= 0xFF):
                errors.append((
                    "FETCH_PARAMS_INVALID",
                    f"signalsToFetch[{entry_idx}]: params[4] record number {v4} out of range (0..0xFF)",
                ))


def _validate_fetch_entries(
    fetch_raw: object,
    manifest: frozenset,
    catalog: frozenset,
    str_sids: frozenset,
    norm_sigs_set: frozenset,
    features: dict,
    min_fetch_interval_ms: int,
    errors: list,
    warnings: list,
    *,
    base_window_periods: dict | None = None,  # W1: collection+upload window periods for conflict check
) -> None:
    """Validate signalsToFetch per spec D5 (stage 4).

    Errors go to ``errors``; non-fatal warnings to ``warnings``.  Both are lists of
    (code, message) tuples.
    """
    if not isinstance(fetch_raw, list):
        errors.append(("FETCH_ENTRY_INVALID", "signalsToFetch must be a list of entry objects"))
        return

    seen_signal_ids: set = set()
    all_fetch_wp: dict = {}  # W1: accumulate fetch condition window periods across all entries

    for i, entry in enumerate(fetch_raw):
        if not isinstance(entry, dict):
            errors.append(("FETCH_ENTRY_INVALID", f"signalsToFetch[{i}] must be an object"))
            continue

        unknown = set(entry.keys()) - _FETCH_ENTRY_ALLOWED_KEYS
        if unknown:
            errors.append(("FETCH_ENTRY_INVALID", f"signalsToFetch[{i}]: unknown field(s) {sorted(unknown)}"))
            continue

        missing = False
        for required in ("signalId", "functionName", "params"):
            if required not in entry:
                errors.append(("FETCH_ENTRY_INVALID", f"signalsToFetch[{i}]: missing required field '{required}'"))
                missing = True
                break
        if missing:
            continue

        sig = entry["signalId"]
        if not _is_integer_value(sig):
            errors.append(("FETCH_ENTRY_INVALID", f"signalsToFetch[{i}].signalId must be an integer"))
            continue
        sig_int = int(sig)
        if sig_int < 1 or sig_int > _SIGNAL_ID_MAX:
            errors.append(("FETCH_ENTRY_INVALID", f"signalsToFetch[{i}].signalId {sig_int} out of range"))
            continue

        if not isinstance(entry["functionName"], str):
            errors.append(("FETCH_ENTRY_INVALID", f"signalsToFetch[{i}].functionName must be a string"))
            continue

        func_name: str = entry["functionName"]

        # --- functionName must be DTC_QUERY (spec F2) --------------------------------
        if func_name != "DTC_QUERY":
            errors.append((
                "FETCH_FUNCTION_UNSUPPORTED",
                f"signalsToFetch[{i}].functionName {func_name!r}: only DTC_QUERY is supported (spec F2)",
            ))

        # --- feature gate: uds_dtc_fetch (spec D5) ------------------------------------
        if features.get("uds_dtc_fetch") is not True:
            errors.append((
                "FEATURE_UDS_DTC_FETCH",
                f"signalsToFetch[{i}]: this deployment's FWE agent does not register DTC_QUERY "
                "(feature uds_dtc_fetch is off)",
            ))

        # --- params: basic type check then DTC_QUERY-specific validation -------------
        params = entry["params"]
        if not isinstance(params, list):
            errors.append(("FETCH_ENTRY_INVALID", f"signalsToFetch[{i}].params must be a list"))
            continue
        param_error = False
        for j, p in enumerate(params):
            if not isinstance(p, (bool, int, float, str, Decimal)):
                errors.append((
                    "FETCH_ENTRY_INVALID",
                    f"signalsToFetch[{i}].params[{j}] must be a number, string, or boolean",
                ))
                param_error = True
                break
        if param_error:
            continue

        # DTC_QUERY-specific param validation (run after basic type check succeeds)
        _validate_dtc_query_params(params, i, errors)

        # --- trigger: exactly one of executionFrequencyMs / conditionBased ----------
        has_freq = "executionFrequencyMs" in entry
        has_cond = "conditionBased" in entry
        if has_freq and has_cond:
            errors.append((
                "FETCH_TRIGGER_EXCLUSIVE",
                f"signalsToFetch[{i}]: exactly one of executionFrequencyMs or conditionBased is required; "
                "got both",
            ))
        elif not has_freq and not has_cond:
            errors.append((
                "FETCH_TRIGGER_EXCLUSIVE",
                f"signalsToFetch[{i}]: exactly one of executionFrequencyMs or conditionBased is required; "
                "got neither",
            ))

        # --- executionFrequencyMs validation -----------------------------------------
        if has_freq:
            freq = entry["executionFrequencyMs"]
            if not _is_integer_value(freq) or not (0 < int(freq) <= _INT64_MAX):
                errors.append((
                    "FETCH_ENTRY_INVALID",
                    f"signalsToFetch[{i}].executionFrequencyMs must be a positive integer",
                ))

        # --- maxExecutionCount validation ---------------------------------------------
        if "maxExecutionCount" in entry:
            count = entry["maxExecutionCount"]
            if not _is_integer_value(count) or not (0 <= int(count) <= _INT64_MAX):
                errors.append((
                    "FETCH_ENTRY_INVALID",
                    f"signalsToFetch[{i}].maxExecutionCount must be a non-negative integer",
                ))

        # --- conditionBased validation -----------------------------------------------
        if has_cond:
            cond_b = entry["conditionBased"]
            if not isinstance(cond_b, dict):
                errors.append(("FETCH_ENTRY_INVALID", f"signalsToFetch[{i}].conditionBased must be an object"))
            else:
                unknown_cb = set(cond_b.keys()) - _CONDITION_BASED_ALLOWED_KEYS
                if unknown_cb:
                    errors.append((
                        "FETCH_ENTRY_INVALID",
                        f"signalsToFetch[{i}].conditionBased: unknown field(s) {sorted(unknown_cb)}",
                    ))

                cond_expr = cond_b.get("conditionExpression")
                if not isinstance(cond_expr, str):
                    errors.append((
                        "FETCH_ENTRY_INVALID",
                        f"signalsToFetch[{i}].conditionBased.conditionExpression is required",
                    ))
                else:
                    # Feature gate: condition_based_fetch must be on
                    if features.get("condition_based_fetch") is not True:
                        errors.append((
                            "FEATURE_CONDITION_BASED_FETCH",
                            f"signalsToFetch[{i}]: condition-based fetch is not enabled in this deployment's "
                            "FWE agent (feature condition_based_fetch is off)",
                        ))

                    # Length: at most 400 characters (spec F7)
                    if len(cond_expr) > _FETCH_COND_EXPR_MAX:
                        errors.append((
                            "FETCH_CONDITION_TOO_LONG",
                            f"signalsToFetch[{i}].conditionBased.conditionExpression is {len(cond_expr)} "
                            f"characters; at most {_FETCH_COND_EXPR_MAX} allowed (spec F7)",
                        ))
                    else:
                        # Parse condition; check signals and function restrictions
                        try:
                            cond_tree, _cd, cond_sigs, _cwp = parse_condition_tree(
                                cond_expr,
                                manifest_signal_ids=frozenset(),  # unknown/undecodable checked below
                                string_signal_ids=str_sids,       # W1: refuse CONDITION_SIGNAL_STRING
                            )
                            # Custom function gate: same as collection conditions
                            if (features.get("custom_function_examples") is not True
                                    and _tree_has_custom_functions(cond_tree)):
                                errors.append((
                                    "FEATURE_CUSTOM_FUNCTION",
                                    f"signalsToFetch[{i}]: custom functions are not enabled in this "
                                    "deployment's FWE agent (feature custom_function_examples is off)",
                                ))
                            if _python_refused(features, cond_tree):
                                errors.append((
                                    "FEATURE_PYTHON_FUNCTION",
                                    f"signalsToFetch[{i}]: python custom functions are not enabled in "
                                    "this deployment's FWE agent (feature python_custom_functions is off)",
                                ))
                            # multi_rising_edge_trigger is refused in fetch conditions (spec F4)
                            if _tree_has_mret(cond_tree):
                                errors.append((
                                    "FETCH_CONDITION_FUNCTION",
                                    f"signalsToFetch[{i}]: multi_rising_edge_trigger is not allowed in "
                                    "fetch conditions (spec F4: fetch conditions evaluate only when "
                                    "inputs change)",
                                ))
                            # Condition signal checks
                            for cond_sig in sorted(int(cs) for cs in cond_sigs):
                                in_cat = cond_sig in catalog
                                in_mfst = cond_sig in manifest
                                if not in_cat and not in_mfst:
                                    errors.append((
                                        "CONDITION_SIGNAL_UNKNOWN",
                                        f"signalsToFetch[{i}]: condition signal {cond_sig} "
                                        "is not in the catalog",
                                    ))
                                elif in_cat and not in_mfst:
                                    errors.append((
                                        "CONDITION_SIGNAL_UNDECODABLE",
                                        f"signalsToFetch[{i}]: condition signal {cond_sig} is in the "
                                        "catalog but the manifest cannot decode it",
                                    ))
                                elif _is_obd_signal(cond_sig):
                                    if features.get("obd_pids") is not True:
                                        errors.append((
                                            "FEATURE_OBD_PIDS",
                                            f"signalsToFetch[{i}]: condition signal {cond_sig} is an "
                                            "OBD-II PID signal; feature obd_pids is off",
                                        ))
                                elif _SOMEIP_SIGNAL_MIN <= cond_sig <= _SOMEIP_SIGNAL_MAX:
                                    if features.get("someip_collection") is not True:
                                        errors.append((
                                            "FEATURE_SOMEIP_COLLECTION",
                                            f"signalsToFetch[{i}]: condition signal {cond_sig} is a "
                                            "SOME/IP signal; feature someip_collection is off",
                                        ))
                            # W1: accumulate fetch condition window periods for post-loop conflict check
                            if _cwp:
                                for sig_id, periods in _cwp.items():
                                    all_fetch_wp.setdefault(sig_id, set()).update(periods)
                        except ConditionError as exc:
                            errors.append((exc.code, f"signalsToFetch[{i}].conditionBased: {str(exc)[:128]}"))

                # triggerMode: RISING_EDGE (default) or ALWAYS
                trigger_mode = cond_b.get("triggerMode") if isinstance(cond_b, dict) else None
                if trigger_mode is not None:
                    if trigger_mode not in ("RISING_EDGE", "ALWAYS"):
                        errors.append((
                            "FETCH_TRIGGER_MODE",
                            f"signalsToFetch[{i}].conditionBased.triggerMode {trigger_mode!r} must be "
                            "RISING_EDGE or ALWAYS",
                        ))
                    elif trigger_mode == "ALWAYS":
                        warnings.append((
                            "FETCH_ALWAYS_INTERVAL",
                            f"signalsToFetch[{i}]: triggerMode ALWAYS queries the ECU at most once per "
                            f"{min_fetch_interval_ms} ms (minFetchTriggerIntervalMs) while the condition "
                            f"holds (spec F5); use RISING_EDGE for edge-triggered queries",
                        ))

        # --- signalId must be in signalsToCollect (spec F6) --------------------------
        if sig_int not in norm_sigs_set:
            errors.append((
                "FETCH_SIGNAL_NOT_COLLECTED",
                f"signalsToFetch[{i}].signalId {sig_int} must be in signalsToCollect "
                "(F6: the fetched value is attached to that collected signal)",
            ))

        # --- signalId must be a DTC_INFO (STRING) signal -----------------------------
        # Only checked when the caller provides string_signal_ids (empty frozenset = unknown)
        if str_sids and sig_int not in str_sids:
            errors.append((
                "FETCH_SIGNAL_NOT_DTC_INFO",
                f"signalsToFetch[{i}].signalId {sig_int} is not a DTC_INFO (STRING) signal",
            ))

        # --- duplicate signalId (one entry per signal, spec D5) ----------------------
        if sig_int in seen_signal_ids:
            errors.append((
                "FETCH_SIGNAL_DUPLICATE",
                f"signalsToFetch: signalId {sig_int} appears more than once (one fetch entry per signal)",
            ))
        else:
            seen_signal_ids.add(sig_int)

        # --- existing manifest check kept for backward compat ------------------------
        if sig_int not in manifest:
            errors.append((
                "FETCH_SIGNAL_UNDECODABLE",
                f"signalsToFetch[{i}].signalId {sig_int} is not in the manifest",
            ))

    # W1: post-loop cross-expression window period conflict check.
    # Merge collection+upload base periods with ALL fetch condition periods, then check.
    # MUTANT-CHECK-W1-upload: base_window_periods must include upload periods, not just collection ✓
    # MUTANT-CHECK-W1-fetch-vs-fetch: all_fetch_wp must accumulate across all entries ✓
    if all_fetch_wp:
        _bp = base_window_periods if base_window_periods is not None else {}
        merged_wp: dict = {}
        for sig_id, periods in _bp.items():
            merged_wp.setdefault(sig_id, set()).update(periods)
        for sig_id, periods in all_fetch_wp.items():
            merged_wp.setdefault(sig_id, set()).update(periods)
        already_conflict = any(e[0] == "WINDOW_PERIOD_CONFLICT" for e in errors)
        if not already_conflict:
            for sig_id, periods in merged_wp.items():
                if len(periods) > 1:
                    errors.append((
                        "WINDOW_PERIOD_CONFLICT",
                        f"signal {sig_id} uses different window periods "
                        f"{sorted(periods)} across the collection, upload and fetch conditions",
                    ))
                    break


def _validate_partitions(
    partitions_raw: object,
    string_signal_ids: frozenset,
    sf_caps: dict,
    campaign_name: str | None,
    coll_window_periods: dict,
    errors: list,
    *,
    catalog_signal_ids: frozenset = frozenset(),
    manifest_signal_ids: frozenset = frozenset(),
    features: dict,
) -> tuple:
    """Validate dataPartitions per spec D11.

    Returns ``(valid_ids, merged_wp)`` where ``valid_ids`` is the set of valid partition ids
    and ``merged_wp`` maps signal_id -> set of window periods across collection + all uploads.
    """
    if not isinstance(partitions_raw, list):
        errors.append(("PARTITION_STORAGE_MISSING", "collectionScheme.dataPartitions must be a list"))
        return set(), dict(coll_window_periods)

    if len(partitions_raw) == 0:
        errors.append(("PARTITION_COUNT", "collectionScheme.dataPartitions must have 1 to 20 partitions; got 0"))
        return set(), dict(coll_window_periods)

    if len(partitions_raw) > 20:
        errors.append((
            "PARTITION_COUNT",
            f"collectionScheme.dataPartitions: at most 20 partitions allowed; got {len(partitions_raw)}",
        ))
        return set(), dict(coll_window_periods)

    max_partition_bytes: int = int(sf_caps.get("max_partition_bytes", 104_857_600))

    seen_ids: set = set()
    seen_locations: set = set()
    valid_ids: set = set()

    # Merged window periods across all expressions (collection + all uploads).
    merged_wp: dict = {}  # signal_id -> set of periods
    for sig_id, periods in coll_window_periods.items():
        merged_wp.setdefault(sig_id, set()).update(periods)

    for idx, partition in enumerate(partitions_raw):
        if not isinstance(partition, dict):
            errors.append(("PARTITION_STORAGE_MISSING", f"dataPartitions[{idx}] must be an object"))
            continue

        # --- id ---
        p_id = partition.get("id")
        if p_id is None:
            errors.append(("PARTITION_ID_INVALID", f"dataPartitions[{idx}]: id is required"))
            continue
        if not isinstance(p_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', p_id):
            errors.append((
                "PARTITION_ID_INVALID",
                f"dataPartitions[{idx}].id: {repr(p_id)[:64]} does not match [A-Za-z0-9_-]{{1,64}}",
            ))
            continue
        if p_id in seen_ids:
            errors.append(("PARTITION_ID_DUPLICATE", f"dataPartitions: duplicate partition id {p_id!r}"))
        else:
            seen_ids.add(p_id)
            valid_ids.add(p_id)

        # --- storageOptions ---
        storage = partition.get("storageOptions")
        if storage is None:
            errors.append(("PARTITION_STORAGE_MISSING", f"dataPartitions[{idx}] ({p_id!r}): storageOptions is required"))
            # Still check uploadOptions so we can collect its window periods.
        elif isinstance(storage, dict):
            # storageLocation
            loc = storage.get("storageLocation")
            if loc is None or not isinstance(loc, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', loc):
                errors.append((
                    "PARTITION_LOCATION_DUPLICATE",
                    f"dataPartitions[{idx}] ({p_id!r}): storageLocation must match [A-Za-z0-9_-]{{1,64}}",
                ))
            elif loc in seen_locations:
                errors.append((
                    "PARTITION_LOCATION_DUPLICATE",
                    f"dataPartitions: storageLocation {loc!r} used by more than one partition",
                ))
            else:
                seen_locations.add(loc)

            # maximumSize: required as a map with valid unit and positive value
            max_size = storage.get("maximumSize")
            if not isinstance(max_size, dict):
                errors.append((
                    "PARTITION_SIZE",
                    f"dataPartitions[{idx}] ({p_id!r}): maximumSize is required and must be a map "
                    "{{unit: MB|GB, value: positive integer}}",
                ))
            else:
                size_unit = max_size.get("unit")
                size_value = max_size.get("value")
                if size_unit not in _SIZE_UNIT_BYTES:
                    errors.append((
                        "PARTITION_SIZE",
                        f"dataPartitions[{idx}] ({p_id!r}): maximumSize.unit must be MB or GB",
                    ))
                elif not _is_integer_value(size_value) or int(size_value) <= 0:
                    errors.append((
                        "PARTITION_SIZE",
                        f"dataPartitions[{idx}] ({p_id!r}): maximumSize.value must be a positive integer",
                    ))
                else:
                    size_bytes = int(size_value) * _SIZE_UNIT_BYTES[size_unit]
                    if size_bytes >= _UINT32_MAX:
                        errors.append((
                            "PARTITION_SIZE",
                            f"dataPartitions[{idx}] ({p_id!r}): maximumSize must be below 2^32 bytes",
                        ))
                    elif size_bytes > max_partition_bytes:
                        cap_mb = max_partition_bytes // _SIZE_UNIT_BYTES["MB"]
                        errors.append((
                            "PARTITION_SIZE",
                            f"dataPartitions[{idx}] ({p_id!r}): maximumSize {int(size_value)} {size_unit} "
                            f"exceeds the per-partition cap ({cap_mb} MB)",
                        ))

            # minimumTimeToLive: required as a map with valid unit and positive value
            ttl = storage.get("minimumTimeToLive")
            if not isinstance(ttl, dict):
                errors.append((
                    "PARTITION_TTL",
                    f"dataPartitions[{idx}] ({p_id!r}): minimumTimeToLive is required and must be a map "
                    "{{unit: HOURS|DAYS|WEEKS, value: positive integer}}",
                ))
            else:
                ttl_unit = ttl.get("unit")
                ttl_value = ttl.get("value")
                if ttl_unit not in _TTL_UNIT_SECONDS:
                    errors.append((
                        "PARTITION_TTL",
                        f"dataPartitions[{idx}] ({p_id!r}): minimumTimeToLive.unit must be HOURS, DAYS, or WEEKS",
                    ))
                elif not _is_integer_value(ttl_value) or int(ttl_value) <= 0:
                    errors.append((
                        "PARTITION_TTL",
                        f"dataPartitions[{idx}] ({p_id!r}): minimumTimeToLive.value must be a positive integer",
                    ))
                else:
                    ttl_seconds = int(ttl_value) * _TTL_UNIT_SECONDS[ttl_unit]
                    if ttl_seconds >= _UINT32_MAX:
                        errors.append((
                            "PARTITION_TTL",
                            f"dataPartitions[{idx}] ({p_id!r}): minimumTimeToLive exceeds 2^32 seconds",
                        ))
                    else:
                        # CMS TTL cap — fail closed: if the cap is absent or mistyped, every TTL is refused
                        ttl_cap = sf_caps.get("max_time_to_live_seconds")
                        if isinstance(ttl_cap, bool) or not isinstance(ttl_cap, int) or ttl_cap <= 0:
                            errors.append((
                                "PARTITION_TTL",
                                f"dataPartitions[{idx}] ({p_id!r}): minimumTimeToLive refused: "
                                "the store_and_forward.max_time_to_live_seconds cap is not configured",
                            ))
                        elif ttl_seconds > ttl_cap:
                            errors.append((
                                "PARTITION_TTL",
                                f"dataPartitions[{idx}] ({p_id!r}): minimumTimeToLive {ttl_seconds} s "
                                f"exceeds the CMS cap of {ttl_cap} s ({ttl_cap / 86_400:g} days)",
                            ))
        else:
            errors.append(("PARTITION_STORAGE_MISSING", f"dataPartitions[{idx}] ({p_id!r}): storageOptions must be an object"))

        # --- uploadOptions ---
        upload = partition.get("uploadOptions")
        if not isinstance(upload, dict) or not isinstance(upload.get("expression"), str):
            errors.append((
                "PARTITION_UPLOAD_MISSING",
                f"dataPartitions[{idx}] ({p_id!r}): uploadOptions.expression (string) is required",
            ))
            continue

        upload_expr: str = upload["expression"]
        try:
            _utree, _udepth, _usig_ids, u_window_periods = parse_condition_tree(
                upload_expr,
                manifest_signal_ids=frozenset(),
                string_signal_ids=string_signal_ids,
            )
            # Signal catalog and manifest checks for upload conditions
            # (same rules as collection condition; spec D11).
            for usig in sorted(_usig_ids):
                in_cat = usig in catalog_signal_ids
                in_mfst = usig in manifest_signal_ids
                if not in_cat and not in_mfst:
                    errors.append((
                        "CONDITION_SIGNAL_UNKNOWN",
                        f"dataPartitions[{idx}] ({p_id!r}) uploadOptions: "
                        f"signal {usig} is not in the catalog",
                    ))
                elif in_cat and not in_mfst:
                    errors.append((
                        "CONDITION_SIGNAL_UNDECODABLE",
                        f"dataPartitions[{idx}] ({p_id!r}) uploadOptions: "
                        f"signal {usig} is in the catalog but the manifest cannot decode it",
                    ))
            # Custom function gate: upload conditions follow the same gate as collection
            # conditions (spec D12; "both validators refuse a feature the setting says is off").
            if (features.get("custom_function_examples") is not True
                    and _tree_has_custom_functions(_utree)):
                errors.append((
                    "FEATURE_CUSTOM_FUNCTION",
                    f"dataPartitions[{idx}] ({p_id!r}) uploadOptions: custom functions "
                    "(math and multi_rising_edge_trigger) are not enabled in this deployment's "
                    "FWE agent (feature custom_function_examples)",
                ))
            if _python_refused(features, _utree):
                errors.append((
                    "FEATURE_PYTHON_FUNCTION",
                    f"dataPartitions[{idx}] ({p_id!r}) uploadOptions: python custom functions are "
                    "not enabled in this deployment's FWE agent (feature python_custom_functions)",
                ))
            # Merge upload condition's window periods into the global set.
            for sig_id, periods in u_window_periods.items():
                merged_wp.setdefault(sig_id, set()).update(periods)
        except ConditionError as exc:
            errors.append((exc.code, f"dataPartitions[{idx}] ({p_id!r}) uploadOptions: {str(exc)[:128]}"))

    # Cross-expression window period conflict (collection vs any upload condition).
    # Only add this error if not already raised within a single expression above.
    already_conflict = any(e[0] == "WINDOW_PERIOD_CONFLICT" for e in errors)
    if not already_conflict:
        for sig_id, periods in merged_wp.items():
            if len(periods) > 1:
                errors.append((
                    "WINDOW_PERIOD_CONFLICT",
                    f"signal {sig_id} uses different window periods "
                    f"{sorted(periods)} across the collection and upload conditions",
                ))
                break  # one error suffices

    # Campaign name pattern for S&F campaigns.
    if campaign_name is None:
        errors.append((
            "PARTITION_NAME_INVALID",
            "dataPartitions: campaign name is required for store-and-forward campaigns "
            "(pass campaign_name to validate_campaign_content)",
        ))
    elif not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]*', campaign_name):
        errors.append((
            "PARTITION_NAME_INVALID",
            f"campaign name {repr(campaign_name)[:64]} must match [A-Za-z0-9][A-Za-z0-9_.:-]*",
        ))

    return valid_ids, merged_wp


def _validate_signal_options(
    scheme: dict,
    norm_sigs: list,
    partition_ids: set,
    errors: list,
) -> None:
    """Validate collectionScheme.signalOptions per D4."""
    signal_options = scheme.get("signalOptions")
    if signal_options is None:
        return
    if not isinstance(signal_options, dict):
        errors.append(("OPTION_VALUE", "collectionScheme.signalOptions must be a map"))
        return

    collected_set: set = set(norm_sigs) if norm_sigs else set()

    for key, opts in signal_options.items():
        # Key must be canonical: only ASCII digits and str(int(key)) == key (no leading zeros,
        # spaces, plus signs, or Unicode digits).
        if not re.fullmatch(r'[0-9]+', key):
            errors.append(("OPTION_VALUE", f"signalOptions key {repr(key)[:32]} must be a plain decimal integer (ASCII digits only, no leading zeros)"))
            continue
        sig_int = int(key)
        if key != str(sig_int):
            errors.append(("OPTION_VALUE", f"signalOptions key {repr(key)[:32]} must be in canonical form (got {sig_int})"))
            continue

        if sig_int not in collected_set:
            errors.append(("SIGNAL_OPTION_NOT_COLLECTED", f"signalOptions: signal {sig_int} is not in signalsToCollect"))
            continue

        if not isinstance(opts, dict):
            errors.append(("OPTION_VALUE", f"signalOptions[{key}] must be an object"))
            continue

        # Unknown or renamed keys inside the entry.
        for opt_key in opts:
            if opt_key not in _SIGNAL_OPT_KNOWN_KEYS:
                if opt_key in _SIGNAL_OPT_RENAMED_KEYS:
                    errors.append(("OPTION_RENAMED",
                        f"signalOptions[{key}].{opt_key}: use the FleetWise field name instead (see docs)"))
                else:
                    errors.append(("OPTION_UNKNOWN",
                        f"signalOptions[{key}].{opt_key}: unknown field in signalOptions entry"))
        # maxSampleCount: integer in [1, cms_sample_buffer_cap] (2b spec D7). Whether this deployment stores
        # multi-sample uploads (the sample lake) is the API's check, not this one: the Java validator has the cap
        # and no lake switch, and both sides must agree on every shared vector.
        if "maxSampleCount" in opts:
            msc = opts["maxSampleCount"]
            if not _is_integer_value(msc) or int(msc) < 1:
                errors.append(("OPTION_VALUE", f"signalOptions[{key}].maxSampleCount must be an integer ≥ 1"))
            elif int(msc) > sample_buffer_cap():
                errors.append((
                    "SAMPLE_BUFFER_OVER_CAP",
                    f"signalOptions[{key}].maxSampleCount {int(msc)} is above the per-signal cap of "
                    f"{sample_buffer_cap()}",
                ))

        # minimumSamplingIntervalMs: integer 0..uint32max
        if "minimumSamplingIntervalMs" in opts:
            msi = opts["minimumSamplingIntervalMs"]
            if not _is_integer_value(msi):
                errors.append(("OPTION_VALUE", f"signalOptions[{key}].minimumSamplingIntervalMs must be an integer"))
            else:
                msi_int = int(msi)
                if not (0 <= msi_int <= _MIN_INTERVAL_MAX):
                    errors.append((
                        "OPTION_VALUE",
                        f"signalOptions[{key}].minimumSamplingIntervalMs {msi_int} out of range "
                        f"[0, {_MIN_INTERVAL_MAX}]",
                    ))

        # dataPartitionId: must be a known partition id; refuse when no partitions defined
        if "dataPartitionId" in opts:
            dpid = opts["dataPartitionId"]
            if not partition_ids:
                errors.append((
                    "PARTITION_SIGNAL_UNKNOWN_ID",
                    f"signalOptions[{key}].dataPartitionId {repr(dpid)[:64]} is set but there are no dataPartitions",
                ))
            elif dpid not in partition_ids:
                errors.append((
                    "PARTITION_SIGNAL_UNKNOWN_ID",
                    f"signalOptions[{key}].dataPartitionId {repr(dpid)[:64]} is not a known partition id",
                ))


# ---------------------------------------------------------------------------
# validate_campaign_content
# ---------------------------------------------------------------------------

def validate_campaign_content(
    content: object,
    *,
    catalog_signal_ids: object,
    manifest_signal_ids: object,
    string_signal_ids: object = frozenset(),
    features: object = None,
    campaign_name: str | None = None,
    retired_signal_ids: object = None,
) -> ValidationResult:
    """Validate a campaign content dict.

    Parameters
    ----------
    content:
        Dict with ``collectionScheme``, ``signalsToCollect``, and optionally ``signalsToFetch``.
    catalog_signal_ids:
        Signal IDs known to the CMS signal catalog.
    manifest_signal_ids:
        Signal IDs the decoder manifest binary can decode.
    string_signal_ids:
        Signal IDs whose data type is STRING (from the MANIFEST snapshot ``stringSignalIds``).
    features:
        Feature-gate dict (spec D12).  ``None`` → read from ``fwe_agent.json``.
    retired_signal_ids:
        Optional ``{retired_id: canonical_id}`` (VSS 6.1 spec D10). When given, signalsToCollect
        converts a retired ID the manifest can't decode to its canonical, as the campaign-sync
        processor does (see ``_validate_signals``). ``None`` (the API's default) keeps IDs as written.
    campaign_name:
        S&F campaign name (keyword only).  When ``dataPartitions`` is non-empty, the name
        must match ``[A-Za-z0-9][A-Za-z0-9_.:-]*``.

    Returns a ``ValidationResult`` with:
    - ``errors``: list of (code, message) tuples; empty means valid.
    - ``undecodable_signals``: sorted list of IDs in the catalog but not the manifest.
    - ``normalized``: deep copy of content with defaults filled in and signalsToCollect
      deduplicated (first-occurrence-wins).
    - ``duplicate_signals``: sorted list of signal IDs that appeared more than once (warnings).
    """
    # --- load agent config ---
    cfg = _agent_config()
    if features is None:
        features = dict(cfg.get("features", {}))
    sf_caps: dict = dict(cfg.get("store_and_forward", {}))
    min_fetch_interval_ms: int = int(
        (cfg.get("fetch") or {}).get("min_trigger_interval_ms", 5000)
    )

    catalog: frozenset = frozenset(catalog_signal_ids)
    manifest: frozenset = frozenset(manifest_signal_ids)
    str_sids: frozenset = frozenset(string_signal_ids)
    retired: dict | None = (
        {int(k): int(v) for k, v in dict(retired_signal_ids).items()}
        if retired_signal_ids is not None else None
    )
    pinned: frozenset = _ids_named_outside_collect(content) if retired else frozenset()
    errors: list = []
    warnings: list = []

    if not isinstance(content, dict):
        errors.append(("TYPE_MISSING", "content must be a dict"))
        return ValidationResult(errors, [], {}, [], [])

    normalized: dict = copy.deepcopy(content)

    # --- top-level content keys -----------------------------------------
    for key in content:
        if key in _ALLOWED_CONTENT_KEYS:
            continue
        if key in _TOP_LEVEL_PLACEMENT_OPTIONS:
            errors.append(("OPTION_PLACEMENT", f"{key}: this option belongs inside collectionScheme, not at the top level"))
        elif key in _SCHEME_FWE_OPTIONS:
            errors.append(("FWE_OPTION_UNSUPPORTED", f"{key}: this option is not supported"))
        else:
            errors.append(("FWE_OPTION_UNSUPPORTED", f"{key}: this option is not supported in stage 1"))

    # --- collectionScheme + type ----------------------------------------
    scheme = content.get("collectionScheme")
    if not isinstance(scheme, dict):
        errors.append(("TYPE_MISSING", "collectionScheme is required"))
        undecodable, dups, norm_sigs = _validate_signals(
            content.get("signalsToCollect"), catalog, manifest, errors, retired, pinned
        )
        normalized["signalsToCollect"] = norm_sigs
        return ValidationResult(errors, undecodable, normalized, dups, [])

    scheme_type = scheme.get("type")

    if not isinstance(scheme_type, str):
        if scheme_type is None:
            errors.append(("TYPE_MISSING", "collectionScheme.type is required"))
        else:
            errors.append((
                "TYPE_UNKNOWN",
                f"collectionScheme.type must be a string; got {type(scheme_type).__name__}",
            ))
        undecodable, dups, norm_sigs = _validate_signals(
            content.get("signalsToCollect"), catalog, manifest, errors, retired, pinned
        )
        normalized["signalsToCollect"] = norm_sigs
        return ValidationResult(errors, undecodable, normalized, dups, [])

    if scheme_type == "":
        errors.append(("TYPE_MISSING", "collectionScheme.type must not be empty"))
        undecodable, dups, norm_sigs = _validate_signals(
            content.get("signalsToCollect"), catalog, manifest, errors, retired, pinned
        )
        normalized["signalsToCollect"] = norm_sigs
        return ValidationResult(errors, undecodable, normalized, dups, [])

    if scheme_type not in ("TIME_BASED", "CONDITION_BASED"):
        errors.append(("TYPE_UNKNOWN", f"collectionScheme.type '{scheme_type}' is not supported"))

    # --- scheme-level key check ----------------------------------------
    allowed_keys = _ALLOWED_SCHEME_KEYS.get(scheme_type, frozenset({"type"}))
    for key in scheme:
        if key in allowed_keys:
            continue
        if key in _SCHEME_RENAMED_OPTIONS:
            errors.append(("OPTION_RENAMED", f"collectionScheme.{key}: use the FleetWise field name instead (see docs)"))
        elif key in _SCHEME_FWE_OPTIONS:
            errors.append(("FWE_OPTION_UNSUPPORTED", f"collectionScheme.{key}: not supported"))
        else:
            errors.append(("SCHEME_FIELD_UNKNOWN", f"collectionScheme.{key}: unknown field for {scheme_type}"))

    # --- type-specific validation ---------------------------------------
    condition_signal_ids: set = set()
    coll_window_periods: dict = {}   # for cross-expression window period check
    _cond_tree = None

    if scheme_type == "TIME_BASED":
        period = scheme.get("periodMs")
        if period is None:
            errors.append(("PERIOD_MISSING", "collectionScheme.periodMs is required"))
        elif not _is_integer_value(period):
            errors.append(("PERIOD_NOT_INTEGER", "collectionScheme.periodMs must be an integer"))
        else:
            period_int = int(period)
            if not (_PERIOD_MIN <= period_int <= _PERIOD_MAX):
                errors.append((
                    "PERIOD_RANGE",
                    f"collectionScheme.periodMs {period_int} out of range [{_PERIOD_MIN}, {_PERIOD_MAX}]",
                ))

        # postTriggerCollectionDuration is not for TIME_BASED
        if "postTriggerCollectionDuration" in scheme:
            errors.append((
                "OPTION_NOT_FOR_TIME_BASED",
                "collectionScheme.postTriggerCollectionDuration is only valid for CONDITION_BASED campaigns",
            ))

    elif scheme_type == "CONDITION_BASED":
        raw_expr = scheme.get("conditionExpression")
        if not isinstance(raw_expr, str):
            raw_expr = ""
        try:
            _cond_tree, _depth, condition_signal_ids, coll_window_periods = parse_condition_tree(
                raw_expr,
                manifest_signal_ids=frozenset(),
                string_signal_ids=str_sids,
            )
            # Custom function gate
            if features.get("custom_function_examples") is not True and _tree_has_custom_functions(_cond_tree):
                errors.append((
                    "FEATURE_CUSTOM_FUNCTION",
                    "conditionExpression: custom functions (math and multi_rising_edge_trigger) "
                    "are not enabled in this deployment's FWE agent (feature custom_function_examples)",
                ))
            if _python_refused(features, _cond_tree):
                errors.append((
                    "FEATURE_PYTHON_FUNCTION",
                    "conditionExpression: python custom functions are not enabled in this "
                    "deployment's FWE agent (feature python_custom_functions)",
                ))
        except ConditionError as exc:
            errors.append((exc.code, str(exc)))

        # triggerMode
        trigger_mode = scheme.get("triggerMode")
        if "triggerMode" in scheme and trigger_mode is None:
            errors.append(("TRIGGER_MODE", "collectionScheme.triggerMode is null; omit it or give RISING_EDGE or ALWAYS"))
        elif trigger_mode is None:
            normalized["collectionScheme"].setdefault("triggerMode", _CONDITION_DEFAULTS["triggerMode"])
        elif trigger_mode not in ("RISING_EDGE", "ALWAYS"):
            errors.append((
                "TRIGGER_MODE",
                f"collectionScheme.triggerMode {trigger_mode!r} must be RISING_EDGE or ALWAYS",
            ))

        # minimumIntervalMs
        min_interval = scheme.get("minimumIntervalMs")
        if "minimumIntervalMs" in scheme and min_interval is None:
            errors.append(("MIN_INTERVAL_NOT_INTEGER", "collectionScheme.minimumIntervalMs is null; omit it or give an integer"))
        elif min_interval is None:
            normalized["collectionScheme"].setdefault("minimumIntervalMs", _CONDITION_DEFAULTS["minimumIntervalMs"])
        elif not _is_integer_value(min_interval):
            errors.append(("MIN_INTERVAL_NOT_INTEGER", "collectionScheme.minimumIntervalMs must be an integer"))
        else:
            min_int = int(min_interval)
            if not (_MIN_INTERVAL_MIN <= min_int <= _MIN_INTERVAL_MAX):
                errors.append((
                    "MIN_INTERVAL_RANGE",
                    f"collectionScheme.minimumIntervalMs {min_int} out of range",
                ))

        # postTriggerCollectionDuration: integer 0..600,000
        ptcd = scheme.get("postTriggerCollectionDuration")
        if "postTriggerCollectionDuration" in scheme and ptcd is None:
            errors.append(("OPTION_VALUE", "collectionScheme.postTriggerCollectionDuration is null; omit it or give an integer"))
        elif ptcd is not None:
            if not _is_integer_value(ptcd):
                errors.append(("OPTION_VALUE", "collectionScheme.postTriggerCollectionDuration must be an integer"))
            else:
                ptcd_int = int(ptcd)
                if not (0 <= ptcd_int <= 600_000):
                    errors.append((
                        "OPTION_VALUE",
                        f"collectionScheme.postTriggerCollectionDuration {ptcd_int} out of range [0, 600000]",
                    ))

        # Condition signal catalog/manifest checks
        for cond_sig in sorted(condition_signal_ids):
            in_cat = cond_sig in catalog
            in_mfst = cond_sig in manifest
            if not in_cat and not in_mfst:
                errors.append((
                    "CONDITION_SIGNAL_UNKNOWN",
                    f"conditionExpression: signal {cond_sig} is not in the catalog",
                ))
            elif in_cat and not in_mfst:
                errors.append((
                    "CONDITION_SIGNAL_UNDECODABLE",
                    f"conditionExpression: signal {cond_sig} is in the catalog "
                    "but the manifest cannot decode it (the condition can never fire)",
                ))

    # --- D4 common options (both types) ---------------------------------

    # spoolingMode
    spooling = scheme.get("spoolingMode")
    if spooling is not None and spooling not in ("OFF", "TO_DISK"):
        errors.append(("OPTION_VALUE", f"collectionScheme.spoolingMode {spooling!r} must be OFF or TO_DISK"))

    # compression
    compression = scheme.get("compression")
    if compression is not None and compression not in ("OFF", "SNAPPY"):
        errors.append(("OPTION_VALUE", f"collectionScheme.compression {compression!r} must be OFF or SNAPPY"))

    # priority
    prio = scheme.get("priority")
    if "priority" in scheme and prio is None:
        errors.append(("OPTION_VALUE", "collectionScheme.priority is null; omit it or give an integer"))
    elif prio is not None:
        if not _is_integer_value(prio):
            errors.append(("OPTION_VALUE", "collectionScheme.priority must be an integer"))
        else:
            prio_int = int(prio)
            if not (0 <= prio_int <= 2_147_483_647):
                errors.append((
                    "OPTION_VALUE",
                    f"collectionScheme.priority {prio_int} out of range [0, 2147483647]",
                ))

    # diagnosticsMode: OFF or SEND_ACTIVE_DTCS (stage 4, needs include_active_dtcs feature)
    diag = scheme.get("diagnosticsMode")
    if diag is not None and diag != "OFF":
        if diag == "SEND_ACTIVE_DTCS":
            if features.get("include_active_dtcs") is not True:
                errors.append((
                    "FEATURE_INCLUDE_ACTIVE_DTCS",
                    "collectionScheme.diagnosticsMode SEND_ACTIVE_DTCS: feature include_active_dtcs "
                    "is off for this deployment",
                ))
            # lake check is API-only (spec D4); Python validator only checks the feature flag
        else:
            errors.append((
                "OPTION_VALUE",
                f"collectionScheme.diagnosticsMode {diag!r}: must be OFF or SEND_ACTIVE_DTCS",
            ))

    # --- D11 partitions / feature gate ---------------------------------
    partition_ids: set = set()
    # W1: base_window_periods starts with collection-only; grows to include upload if S&F is on.
    base_window_periods: dict = dict(coll_window_periods)
    if "dataPartitions" in scheme:
        if features.get("store_and_forward") is not True:
            errors.append((
                "FEATURE_STORE_AND_FORWARD",
                "collectionScheme.dataPartitions: this deployment's FWE agent isn't built with "
                "store and forward (feature store_and_forward)",
            ))
        else:
            partition_ids, base_window_periods = _validate_partitions(
                scheme["dataPartitions"],
                str_sids,
                sf_caps,
                campaign_name,
                coll_window_periods,
                errors,
                catalog_signal_ids=catalog,
                manifest_signal_ids=manifest,
                features=features,
            )

    # --- signals --------------------------------------------------------
    signals_raw = content.get("signalsToCollect")
    undecodable, dups, norm_sigs = _validate_signals(signals_raw, catalog, manifest, errors, retired, pinned)
    normalized["signalsToCollect"] = norm_sigs

    # --- Stage 4: OBD / SOME/IP feature checks for signalsToCollect ----
    norm_sigs_set: frozenset = frozenset(norm_sigs)
    for sig in norm_sigs:
        if _is_obd_signal(sig):
            if features.get("obd_pids") is not True:
                errors.append((
                    "FEATURE_OBD_PIDS",
                    f"signalsToCollect: signal {sig} is an OBD-II PID signal; "
                    "feature obd_pids is off for this deployment",
                ))
        elif _SOMEIP_SIGNAL_MIN <= sig <= _SOMEIP_SIGNAL_MAX:
            if features.get("someip_collection") is not True:
                errors.append((
                    "FEATURE_SOMEIP_COLLECTION",
                    f"signalsToCollect: signal {sig} is a SOME/IP signal; "
                    "feature someip_collection is off for this deployment",
                ))

    # --- Stage 4: OBD / SOME/IP feature checks for condition signals ----
    for cond_sig in sorted(condition_signal_ids):
        cs_int = int(cond_sig)
        if _is_obd_signal(cs_int):
            if features.get("obd_pids") is not True:
                errors.append((
                    "FEATURE_OBD_PIDS",
                    f"conditionExpression: signal {cs_int} is an OBD-II PID signal; "
                    "feature obd_pids is off for this deployment",
                ))
        elif _SOMEIP_SIGNAL_MIN <= cs_int <= _SOMEIP_SIGNAL_MAX:
            if features.get("someip_collection") is not True:
                errors.append((
                    "FEATURE_SOMEIP_COLLECTION",
                    f"conditionExpression: signal {cs_int} is a SOME/IP signal; "
                    "feature someip_collection is off for this deployment",
                ))

    # --- signalOptions validation (needs norm_sigs and partition_ids) ---
    _validate_signal_options(scheme, norm_sigs, partition_ids, errors)

    # --- signalsToFetch -------------------------------------------------
    if "signalsToFetch" in content:
        _validate_fetch_entries(
            content["signalsToFetch"],
            manifest,
            catalog,
            str_sids,
            norm_sigs_set,
            features,
            min_fetch_interval_ms,
            errors,
            warnings,
            base_window_periods=base_window_periods,  # W1: collection+upload periods for conflict check
        )

    # --- held signals (fail closed; HELD_SIGNALS) -----------------------
    errors.extend(_held_signal_errors(content, norm_sigs))

    return ValidationResult(errors, undecodable, normalized, dups, warnings)


# ── Per-model routing (D5, 2c T5.1a) ────────────────────────────────────────


def _model_version_key(row: dict):
    """Sort key: integer versions rank above lexical ones (mirrors commands_lambda._version_key)."""
    v = row.get("modelManifestVersion", "")
    try:
        return (1, int(v), "")
    except (ValueError, TypeError):
        return (0, 0, str(v))


def select_active_models(model_rows: list) -> dict:
    """model name → decoderManifestRef of its highest ACTIVE row (spec D2).

    Non-integer versions rank below every integer.
    Rows without a non-blank ``modelManifestName`` are ignored.
    A blank or absent ref maps to ``None``.
    """
    best: dict = {}
    for row in model_rows:
        name = row.get("modelManifestName")
        if not name or not isinstance(name, str) or not name.strip():
            continue
        if row.get("status") != "ACTIVE":
            continue
        if name not in best or _model_version_key(row) > _model_version_key(best[name]):
            best[name] = row
    result: dict = {}
    for name, row in best.items():
        ref = row.get("decoderManifestRef")
        result[name] = (ref if isinstance(ref, str) and ref.strip() else None)
    return result


def resolve_model_base(
    model_name: str | None,
    model_refs: dict,
    published_bases,
) -> tuple:
    """Return ``(base, None)`` when a vehicle's model resolves, else ``(None, reason)`` (retire spec D3).

    There is no baseline fallback: an unresolved car is skipped. Reason strings are the D3 reasons
    (``manifest_resolution_vectors.json``). No S3: broken-build SKIP cases are the processor's concern.
    """
    published = frozenset(published_bases)
    # Java isBlank: empty or whitespace-only → "no model" (S5 parity).
    if not model_name or not str(model_name).strip():
        return (None, "no model")
    if model_name not in model_refs:
        return (None, f"unknown model {model_name}")
    ref = model_refs[model_name]
    if ref is None:
        return (None, "model has no decoderManifestRef")
    if ref not in published:
        return (None, f"{ref} not published")
    return (ref, None)


def _condition_signal_ids(scheme: object) -> frozenset:
    """Signal IDs a scheme's ``conditionExpression`` names, from the real parser (empty when absent or unparsable;
    the content validator reports a parse error itself)."""
    if not isinstance(scheme, dict) or "conditionExpression" not in scheme:
        return frozenset()
    expr = scheme.get("conditionExpression")
    if not isinstance(expr, str) or not expr:
        return frozenset()
    try:
        _tree, _depth, ids, _wins = parse_condition_tree(expr, manifest_signal_ids=frozenset(), string_signal_ids=frozenset())
    except ConditionError:
        return frozenset()
    return frozenset(int(i) for i in ids)


def _sanitize_manifest_id(value: str, max_len: int = 300) -> str:
    """Sanitize a manifest ID value for embedding in an error reason string.

    Matches Java CampaignSchemeValidator.sanitize: only chars < 0x20 and U+007F are
    replaced with their Unicode escape (lowercase \\uXXXX).  Appending stops once the
    output length reaches max_len, so the output may exceed max_len by one escape (up
    to max_len + 5 chars), matching Java's loop-condition semantics.
    """
    out: list = []
    out_len = 0
    for ch in value:
        if out_len >= max_len:
            break
        cp = ord(ch)
        if cp < 0x20 or cp == 0x7F:
            esc = f"\\u{cp:04x}"
            out.append(esc)
            out_len += len(esc)
        else:
            out.append(ch)
            out_len += 1
    return "".join(out)


def route_for_manifest(row: dict, manifest: dict) -> dict:
    """Route a campaign row for a specific car's decoder manifest (spec D5 rules 1-4).

    Parameters
    ----------
    row:
        Campaign row merged with content fields (collectionScheme, signalsToCollect, etc.).
        A blank ``restrictToDecoderManifest`` or ``decoderManifestId`` counts as absent.
    manifest:
        ``{baseName, syncId, signalIds, [stringSignalIds]}`` for the car's resolved manifest.

    Returns
    -------
    dict with keys: ``sent`` (bool), ``code`` (str|None), ``undecodableSignals`` (list[int]),
    ``reason`` (str|None).  For RESTRICTED/LEGACY_MANIFEST_ID, ``reason`` equals the Java
    notSentReason.  For a content refusal, ``reason`` is ``"<CODE>: <first message>"``.
    """
    base_name: str = manifest["baseName"]
    signal_ids: frozenset = frozenset(int(s) for s in manifest.get("signalIds", []))
    string_ids: frozenset = frozenset(int(s) for s in manifest.get("stringSignalIds", []))

    # Rule 1: pin present (non-blank) and != car's manifest base → RESTRICTED.
    # A blank pin counts as absent (architect, decisions 2026-12-03 16:00Z).
    pin = row.get("restrictToDecoderManifest")
    if isinstance(pin, str) and not pin.strip():
        pin = None
    if pin is not None and pin != base_name:
        reason = f"RESTRICTED: restricted to {pin}; this car uses {base_name}"
        return {"sent": False, "code": "RESTRICTED", "undecodableSignals": [], "reason": reason}

    # Rule 2: no pin, any non-blank legacy decoderManifestId → LEGACY_MANIFEST_ID (retire spec D4: no baseline
    # exemption). A blank legacy value counts as absent.
    legacy_id = row.get("decoderManifestId")
    if isinstance(legacy_id, str) and not legacy_id.strip():
        legacy_id = None
    if pin is None and legacy_id is not None:
        reason = f"LEGACY_MANIFEST_ID: {_sanitize_manifest_id(legacy_id)}; remove it, or set restrictToDecoderManifest"
        return {"sent": False, "code": "LEGACY_MANIFEST_ID", "undecodableSignals": [], "reason": reason}

    # Rule 3: validate content against the car's manifest.
    # Extract content fields only to avoid FWE_OPTION_UNSUPPORTED on campaign-row keys.
    content: dict = {k: row[k] for k in ("collectionScheme", "signalsToCollect", "signalsToFetch") if k in row}

    # Build catalog as manifest IDs ∪ every signal ID the content names, so nothing fires
    # SIGNAL_UNKNOWN — a signal outside the manifest is undecodable, never unknown.
    all_content_sigs: set = set()
    for sig in content.get("signalsToCollect") or []:
        try:
            all_content_sigs.add(int(sig))
        except (ValueError, TypeError):
            pass
    for entry in content.get("signalsToFetch") or []:
        if isinstance(entry, dict) and "signalId" in entry:
            try:
                all_content_sigs.add(int(entry["signalId"]))
            except (ValueError, TypeError):
                pass
    all_content_sigs |= _condition_signal_ids(content.get("collectionScheme"))

    catalog_for_validation: frozenset = signal_ids | frozenset(all_content_sigs)

    vr = validate_campaign_content(
        content,
        catalog_signal_ids=catalog_for_validation,
        manifest_signal_ids=signal_ids,
        string_signal_ids=string_ids,
        campaign_name=row.get("campaignName"),  # S&F partition name validator
    )

    if vr.errors:
        code = vr.errors[0][0]
        msg = vr.errors[0][1]
        return {
            "sent": False,
            "code": code,
            "undecodableSignals": vr.undecodable_signals,
            "reason": f"{code}: {msg}",
        }

    # Rule 3 continued: NO_DECODABLE_SIGNALS fires only when no other error is present
    # and every collected signal is undecodable by this car's manifest
    # (mirrors CampaignSchemeValidator.java lines 775-790).
    norm_sigs: list = vr.normalized.get("signalsToCollect") or []
    if norm_sigs and len(vr.undecodable_signals) == len(norm_sigs):
        msg = "no collected signal is decodable by this car's decoder manifest"
        return {
            "sent": False,
            "code": "NO_DECODABLE_SIGNALS",
            "undecodableSignals": vr.undecodable_signals,
            "reason": f"NO_DECODABLE_SIGNALS: {msg}",
        }

    # Rule 4: sent — undecodable signals remain as warnings.
    return {"sent": True, "code": None, "undecodableSignals": vr.undecodable_signals, "reason": None}


def coverage_by_model(
    content: dict,
    models: list,
    manifests: dict,
    campaign_name: "str | None" = None,
) -> list:
    """Per-model routing coverage for campaign content (spec D5).

    Parameters
    ----------
    content:
        Campaign content (collectionScheme, signalsToCollect, etc.).
        A ``restrictToDecoderManifest`` key applies: other models get ``code='RESTRICTED'``.
    models:
        Raw model-manifest rows (all versions, all statuses).
    manifests:
        Published manifests: base → ``{baseName, syncId, signalIds, [stringSignalIds]}``.
    campaign_name:
        S&F campaign name forwarded to ``route_for_manifest`` via ``campaignName`` (W4).
        Without it, store-and-forward content gets ``PARTITION_NAME_INVALID`` on every model.

    Returns
    -------
    One dict per ACTIVE model, sorted by ``modelManifestName``, with keys:
    ``modelManifestName``, ``decoderManifest``, ``decoderManifestSyncId``,
    ``unresolvedReason``, ``undecodableSignals``, ``conditionDecodable``,
    ``code`` (None = sent). A model that doesn't resolve (retire spec D3) has ``code='MANIFEST_UNRESOLVED'``,
    ``unresolvedReason`` = the D3 reason and ``decoderManifest`` null.
    """
    model_refs: dict = select_active_models(models)
    published_bases = set(manifests.keys())

    # Pre-extract condition signals for conditionDecodable.
    scheme = content.get("collectionScheme")
    has_condition = isinstance(scheme, dict) and "conditionExpression" in scheme
    cond_sigs: frozenset = _condition_signal_ids(scheme)

    # Inject campaign_name so route_for_manifest passes it to validate_campaign_content
    # for S&F partition name validation (W4).
    _row_content = {**content, "campaignName": campaign_name} if campaign_name else content

    results: list = []
    for name in sorted(model_refs.keys()):
        base, unresolved_reason = resolve_model_base(name, model_refs, published_bases)
        if base is None:
            results.append({
                "modelManifestName": name,
                "decoderManifest": None,
                "decoderManifestSyncId": None,
                "unresolvedReason": unresolved_reason,
                "undecodableSignals": [],
                "conditionDecodable": False,
                "code": "MANIFEST_UNRESOLVED",
            })
            continue
        m = manifests[base]  # resolve_model_base only returns a base in ``manifests``

        route = route_for_manifest(_row_content, m)

        # conditionDecodable: True when no condition, or all condition signals are in manifest.
        if not has_condition or not cond_sigs:
            condition_decodable = True
        else:
            m_signal_ids: frozenset = frozenset(int(s) for s in m.get("signalIds", []))
            condition_decodable = all(s in m_signal_ids for s in cond_sigs)

        results.append({
            "modelManifestName": name,
            "decoderManifest": base,
            "decoderManifestSyncId": m.get("syncId"),
            "unresolvedReason": None,
            "undecodableSignals": route["undecodableSignals"],
            "conditionDecodable": condition_decodable,
            "code": route["code"],
        })

    return results
