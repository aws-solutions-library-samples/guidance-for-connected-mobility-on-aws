# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Campaign option helpers — no I/O at import.

``estimator_groups(content)``
    Turn a campaign content row into one entry for
    ``fwe_collection_estimate.estimate``'s ``campaigns`` list (spec
    2026-12-02-fwe-campaign-expressiveness § D6).

    For CONDITION_BASED schemes, ``minimumIntervalMs`` defaults to
    ``campaign_validation._CONDITION_DEFAULTS["minimumIntervalMs"]`` (1000 ms)
    when the key is absent from the stored row, mirroring the validator's own
    normalisation step.  An explicit value — including 0 — is used as given.

Spec: 2026-12-02-fwe-campaign-expressiveness § D6.
"""
from __future__ import annotations


def _lenient_int(value) -> int:
    """Return ``int(value)`` or 0 when the value cannot be converted.

    Accepts ``int``, ``Decimal``, and numeric strings.  Returns 0 for ``None``,
    non-numeric strings (``'x'``), float strings (``'1000.0'`` would raise for
    plain ``int()``), or any other non-integer type such as a dict.  Mirrors the
    lenient approach of ``campaign_validation.snf_scheme_bytes``.
    """
    if value is None:
        return 0
    try:
        return int(value)
    except (ValueError, TypeError):
        return 0


def estimator_groups(content: dict) -> dict:
    """Return one ``campaigns`` list entry for ``fwe_collection_estimate.estimate``.

    Produces one keyed signal group per signal in ``signalsToCollect``
    (deduplicated, in first-occurrence order).  Signals that appear only in
    ``conditionExpression`` are not in ``signalsToCollect`` and are therefore
    not included here.

    Args:
        content: Campaign content dict (as stored in DynamoDB / passed to the
            validator).  Keys used: ``collectionScheme`` (with ``type``,
            ``periodMs``, ``minimumIntervalMs``, ``postTriggerCollectionDuration``,
            ``signalOptions``, ``dataPartitions``), ``signalsToCollect``.

    Returns:
        {
            "signal_groups": [
                {
                    "count": 1,
                    "buffer_size": int,   # maxSampleCount or 1
                    "signal_key": "<id>:<minimumSamplingIntervalMs or 0>",
                }
            ],
            "upload_interval_s": float | None,  # None for CONDITION_BASED
            "worst_case_interval_s": float | None,
                # CONDITION_BASED: max(minimumIntervalMs, postTriggerCollectionDuration) / 1000
                # as float; an absent minimumIntervalMs counts as the validator's default
                # (1000 ms), so None only when both are explicitly 0 (or the duration is
                # absent and the interval is 0).  TIME_BASED: None.
            "stored_bytes": int,
                # Total storageOptions.maximumSize across dataPartitions (bytes).  0 when none.
        }

    The shape matches the ``campaigns`` list element accepted by
    ``fwe_collection_estimate.estimate`` (2b spec § D7, function ``estimate``).
    """
    scheme: dict = content.get("collectionScheme") or {}
    signals_to_collect: list = content.get("signalsToCollect") or []
    signal_options_map: dict = scheme.get("signalOptions") or {}

    # Build one group per collected signal (deduplicated, in order).
    seen: set = set()
    groups: list = []
    for sig_id in signals_to_collect:
        if sig_id in seen:
            continue
        seen.add(sig_id)
        opts: dict = signal_options_map.get(str(int(sig_id))) or {}
        # maxSampleCount or 1: absent/0 → 1
        buffer_size: int = int(opts.get("maxSampleCount") or 1)  # int(): boto3 rows carry Decimal
        # minimumSamplingIntervalMs or 0: absent → 0
        min_interval: int = int(opts.get("minimumSamplingIntervalMs") or 0)
        groups.append({
            "count": 1,
            "buffer_size": buffer_size,
            "signal_key": f"{int(sig_id)}:{min_interval}",
        })

    scheme_type: str = scheme.get("type") or ""
    if scheme_type == "TIME_BASED":
        upload_interval_s: float | None = float(scheme.get("periodMs") or 0) / 1000.0
        worst_case_interval_s: float | None = None
    else:
        # CONDITION_BASED (and any unknown type): event-triggered, no upload interval.
        upload_interval_s = None
        # When minimumIntervalMs is absent from the stored row, use the validator's default
        # (1000 ms) so the estimator agrees with what the validator normalises.  An explicit
        # value — including 0 — is kept as given.
        from campaign_validation import _CONDITION_DEFAULTS as _CD
        if "minimumIntervalMs" in scheme:
            min_interval_ms: int = _lenient_int(scheme["minimumIntervalMs"])
        else:
            min_interval_ms = _CD["minimumIntervalMs"]
        post_trigger_ms: int = _lenient_int(scheme.get("postTriggerCollectionDuration"))
        worst_ms: int = max(min_interval_ms, post_trigger_ms)
        worst_case_interval_s = float(worst_ms) / 1000.0 if worst_ms > 0 else None

    # Same reader as the validator (spec D11 units), so the estimate and the S&F caps agree.
    from campaign_validation import snf_scheme_bytes
    stored_bytes: int = snf_scheme_bytes(scheme)

    return {
        "signal_groups": groups,
        "upload_interval_s": upload_interval_s,
        "worst_case_interval_s": worst_case_interval_s,
        "stored_bytes": stored_bytes,
    }
