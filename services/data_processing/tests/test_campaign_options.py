# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for campaign_options.estimator_groups.

Spec: 2026-12-02-fwe-campaign-expressiveness § D6.

Coverage:
  1. TIME_BASED: upload_interval_s = periodMs/1000, groups keyed by signal
  2. CONDITION_BASED: upload_interval_s = None
  3. No signalOptions: buffer_size=1, interval=0
  4. maxSampleCount and minimumSamplingIntervalMs taken from signalOptions
  5. Deduplication in signalsToCollect order (first occurrence wins)
  6. Condition-only signal (not in signalsToCollect) excluded  [M3]
  7. signal_key includes minimumSamplingIntervalMs  [M2]
  8. Empty signalsToCollect → no groups
"""
from __future__ import annotations

import os
import sys

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_LAMBDA = os.path.join(os.path.dirname(_HERE), "lambda")
if _LAMBDA not in sys.path:
    sys.path.insert(0, _LAMBDA)

from campaign_options import estimator_groups  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _keys(result: dict) -> list[str]:
    return [g["signal_key"] for g in result["signal_groups"]]


def _ids(result: dict) -> list[int]:
    return [int(g["signal_key"].split(":")[0]) for g in result["signal_groups"]]


# ---------------------------------------------------------------------------
# 1. TIME_BASED: upload_interval_s = periodMs / 1000
# ---------------------------------------------------------------------------

def test_time_based_upload_interval():
    content = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000},
        "signalsToCollect": [40],
    }
    result = estimator_groups(content)
    assert result["upload_interval_s"] == 30.0


def test_time_based_groups_in_order():
    content = {
        "collectionScheme": {
            "type": "TIME_BASED",
            "periodMs": 10000,
            "signalOptions": {
                "40": {"maxSampleCount": 5, "minimumSamplingIntervalMs": 500},
                "41": {"minimumSamplingIntervalMs": 1000},
            },
        },
        "signalsToCollect": [40, 41],
    }
    result = estimator_groups(content)
    assert len(result["signal_groups"]) == 2
    g0, g1 = result["signal_groups"]
    assert g0 == {"count": 1, "buffer_size": 5, "signal_key": "40:500"}
    assert g1 == {"count": 1, "buffer_size": 1, "signal_key": "41:1000"}


# ---------------------------------------------------------------------------
# 2. CONDITION_BASED: upload_interval_s = None
# ---------------------------------------------------------------------------

def test_condition_based_upload_interval_is_none():
    content = {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "signal(66) < 1",
        },
        "signalsToCollect": [66],
    }
    result = estimator_groups(content)
    assert result["upload_interval_s"] is None


# ---------------------------------------------------------------------------
# 3. No signalOptions → defaults
# ---------------------------------------------------------------------------

def test_no_signal_options_defaults():
    content = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 5000},
        "signalsToCollect": [30],
    }
    result = estimator_groups(content)
    assert result["signal_groups"][0] == {
        "count": 1,
        "buffer_size": 1,
        "signal_key": "30:0",
    }


# ---------------------------------------------------------------------------
# 4. maxSampleCount and minimumSamplingIntervalMs
# ---------------------------------------------------------------------------

def test_max_sample_count_used_as_buffer_size():
    content = {
        "collectionScheme": {
            "type": "TIME_BASED",
            "periodMs": 10000,
            "signalOptions": {"99": {"maxSampleCount": 150}},
        },
        "signalsToCollect": [99],
    }
    result = estimator_groups(content)
    assert result["signal_groups"][0]["buffer_size"] == 150


def test_missing_max_sample_count_defaults_to_one():
    content = {
        "collectionScheme": {
            "type": "TIME_BASED",
            "periodMs": 10000,
            "signalOptions": {"99": {"minimumSamplingIntervalMs": 100}},
        },
        "signalsToCollect": [99],
    }
    result = estimator_groups(content)
    assert result["signal_groups"][0]["buffer_size"] == 1


# ---------------------------------------------------------------------------
# 5. Deduplication in first-occurrence order
# ---------------------------------------------------------------------------

def test_deduplication():
    content = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 10000},
        "signalsToCollect": [10, 20, 10, 30],  # 10 appears twice
    }
    result = estimator_groups(content)
    assert _ids(result) == [10, 20, 30]  # 10 counted once, in order


# ---------------------------------------------------------------------------
# 6. M3: condition-only signal excluded
# ---------------------------------------------------------------------------

def test_condition_only_signal_excluded():
    """Signal 200 is in conditionExpression but NOT in signalsToCollect.

    M3 mutant: code that also extracts signal IDs from conditionExpression
    would include 200 in the groups — this test catches that.
    """
    content = {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "signal(200) > 0.5",
        },
        "signalsToCollect": [100],  # 200 is condition-only, not collected
    }
    result = estimator_groups(content)
    assert _ids(result) == [100]
    assert 200 not in _ids(result)


def test_condition_only_multiple_conditions():
    """Several condition-only signals, only collected signals appear."""
    content = {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "signal(5) > 0 && signal(6) < 10",
        },
        "signalsToCollect": [7, 8],  # 5 and 6 are condition-only
    }
    result = estimator_groups(content)
    assert set(_ids(result)) == {7, 8}


# ---------------------------------------------------------------------------
# 7. M2: signal_key includes minimumSamplingIntervalMs
# ---------------------------------------------------------------------------

def test_signal_key_includes_interval():
    """M2 mutant: code producing just '<id>' (no interval) is caught here."""
    content = {
        "collectionScheme": {
            "type": "TIME_BASED",
            "periodMs": 10000,
            "signalOptions": {"55": {"minimumSamplingIntervalMs": 250}},
        },
        "signalsToCollect": [55],
    }
    result = estimator_groups(content)
    key = result["signal_groups"][0]["signal_key"]
    assert key == "55:250"
    assert ":" in key


def test_signal_key_zero_interval():
    """Absent minimumSamplingIntervalMs → ':0' in the key."""
    content = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 10000},
        "signalsToCollect": [70],
    }
    result = estimator_groups(content)
    assert result["signal_groups"][0]["signal_key"] == "70:0"


# ---------------------------------------------------------------------------
# 8. Empty signalsToCollect → no groups
# ---------------------------------------------------------------------------

def test_empty_signals_to_collect():
    content = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 10000},
        "signalsToCollect": [],
    }
    result = estimator_groups(content)
    assert result["signal_groups"] == []
    assert result["upload_interval_s"] == 10.0


def test_missing_signals_to_collect():
    content = {"collectionScheme": {"type": "TIME_BASED", "periodMs": 10000}}
    result = estimator_groups(content)
    assert result["signal_groups"] == []


def test_dynamodb_decimal_numbers():
    """Rows read through boto3's resource API carry Decimal; the groups must equal the int version."""
    from decimal import Decimal
    plain = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000,
                             "signalOptions": {"40": {"maxSampleCount": 5, "minimumSamplingIntervalMs": 100}}},
        "signalsToCollect": [40, 44],
    }
    ddb = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": Decimal("30000"),
                             "signalOptions": {"40": {"maxSampleCount": Decimal("5"),
                                                      "minimumSamplingIntervalMs": Decimal("100")}}},
        "signalsToCollect": [Decimal("40"), Decimal("44")],
    }
    assert estimator_groups(ddb) == estimator_groups(plain)
    assert estimator_groups(ddb)["signal_groups"][0] == {"count": 1, "buffer_size": 5, "signal_key": "40:100"}
    assert type(estimator_groups(ddb)["signal_groups"][0]["buffer_size"]) is int


# ---------------------------------------------------------------------------
# T9.1 — worst_case_interval_s and stored_bytes (spec D6)
# ---------------------------------------------------------------------------

def test_worst_case_interval_condition_minimum_interval_ms():
    """M1: worst_case_interval_s is computed from minimumIntervalMs."""
    content = {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "signal(66) < 1",
            "minimumIntervalMs": 5000,
        },
        "signalsToCollect": [66],
    }
    result = estimator_groups(content)
    assert result["worst_case_interval_s"] == 5.0


def test_worst_case_interval_condition_post_trigger():
    """M1: worst_case_interval_s is computed from postTriggerCollectionDuration."""
    content = {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "signal(66) < 1",
            "postTriggerCollectionDuration": 3000,
        },
        "signalsToCollect": [66],
    }
    result = estimator_groups(content)
    assert result["worst_case_interval_s"] == 3.0


def test_worst_case_interval_uses_max_not_min():
    """M2: max(minimumIntervalMs, postTriggerCollectionDuration), not min."""
    content = {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "signal(66) < 1",
            "minimumIntervalMs": 2000,
            "postTriggerCollectionDuration": 5000,  # 5 s > 2 s
        },
        "signalsToCollect": [66],
    }
    result = estimator_groups(content)
    # max wins: 5.0, not 2.0
    assert result["worst_case_interval_s"] == 5.0, (
        f"expected 5.0 (max), got {result['worst_case_interval_s']!r}"
    )


def test_worst_case_interval_uses_default_when_key_absent():
    """MUST 1: absent minimumIntervalMs key → validator default 1000 ms → 1.0 s.

    Before the fix this returned None (0 from .get()) instead of 1.0.
    Updated from the original test_worst_case_interval_none_when_both_absent.
    """
    content = {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "signal(66) < 1",
        },
        "signalsToCollect": [66],
    }
    result = estimator_groups(content)
    assert result["worst_case_interval_s"] == 1.0, (
        f"absent minimumIntervalMs must use default 1000 ms → 1.0 s; "
        f"got {result['worst_case_interval_s']!r}"
    )


def test_worst_case_interval_explicit_zero_kept():
    """MUST 1: explicit minimumIntervalMs=0 is kept as 0 → None (not overridden by default)."""
    content = {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "signal(66) < 1",
            "minimumIntervalMs": 0,
        },
        "signalsToCollect": [66],
    }
    result = estimator_groups(content)
    assert result["worst_case_interval_s"] is None, (
        f"explicit 0 must be kept (worst_ms=0 → None); "
        f"got {result['worst_case_interval_s']!r}"
    )


def test_worst_case_interval_explicit_250_kept():
    """MUST 1: explicit minimumIntervalMs=250 → 0.25 s."""
    content = {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "signal(66) < 1",
            "minimumIntervalMs": 250,
        },
        "signalsToCollect": [66],
    }
    result = estimator_groups(content)
    assert result["worst_case_interval_s"] == 0.25, (
        f"explicit 250 ms must give 0.25 s; got {result['worst_case_interval_s']!r}"
    )


def test_worst_case_interval_none_for_time_based():
    """worst_case_interval_s is None for TIME_BASED."""
    content = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000},
        "signalsToCollect": [40],
    }
    result = estimator_groups(content)
    assert result["worst_case_interval_s"] is None


def test_stored_bytes_sums_partitions():
    """stored_bytes sums storageOptions.maximumSize bytes across dataPartitions."""
    content = {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "signal(66) < 1",
            "dataPartitions": [
                {"id": "p1", "storageOptions": {"maximumSize": {"unit": "MB", "value": 50}}},
            ],
        },
        "signalsToCollect": [66],
    }
    result = estimator_groups(content)
    assert result["stored_bytes"] == 50 * 1_048_576


def test_stored_bytes_zero_when_no_partitions():
    """stored_bytes is 0 when no dataPartitions."""
    content = {
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000},
        "signalsToCollect": [40],
    }
    result = estimator_groups(content)
    assert result["stored_bytes"] == 0


def test_worst_case_interval_decimal_values():
    """Decimal values from boto3 work for minimumIntervalMs and postTrigger."""
    from decimal import Decimal
    content = {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "signal(66) < 1",
            "minimumIntervalMs": Decimal("4000"),
            "postTriggerCollectionDuration": Decimal("6000"),
        },
        "signalsToCollect": [66],
    }
    result = estimator_groups(content)
    assert result["worst_case_interval_s"] == 6.0  # max(4000,6000)/1000

# ---------------------------------------------------------------------------
# F9A.1 — MUST 5: lenient wci field reads (review g9 cycle 1 W5)
# ---------------------------------------------------------------------------
# Named mutant: restoring `int()` strict → raises for '1000.0', 'x', a dict.
# The lenient reader treats those as absent (0), so worst_case_interval_s=None.

import os as _os
import sys as _sys

_HERE_OPT = _os.path.dirname(_os.path.abspath(__file__))
_LAMBDA_OPT = _os.path.join(_os.path.dirname(_HERE_OPT), "lambda")
if _LAMBDA_OPT not in _sys.path:
    _sys.path.insert(0, _LAMBDA_OPT)

from fwe_collection_estimate import estimate as _estimate, load_profile_data as _load_profile  # noqa: E402


def _base_condition_content(sig_ids, min_ms=1000, post_ms=0, buffer=1):
    """CONDITION_BASED content with given signal IDs, interval fields, and buffer."""
    signal_options = {str(sid): {"maxSampleCount": buffer} for sid in sig_ids}
    return {
        "collectionScheme": {
            "type": "CONDITION_BASED",
            "conditionExpression": "signal(66) < 1",
            "minimumIntervalMs": min_ms,
            "postTriggerCollectionDuration": post_ms,
            "signalOptions": signal_options,
        },
        "signalsToCollect": list(sig_ids),
    }


class TestLenientWciRead:
    """MUST 5: float-string, non-numeric string, and dict values in wci fields count as absent."""

    def test_float_string_counts_as_absent(self):
        """'1000.0' for minimumIntervalMs → int() would raise; lenient reads it as 0 (absent)."""
        content = {
            "collectionScheme": {
                "type": "CONDITION_BASED",
                "conditionExpression": "signal(66) < 1",
                "minimumIntervalMs": "1000.0",
            },
            "signalsToCollect": [66],
        }
        result = estimator_groups(content)
        # Both fields unreadable → worst_ms = max(0, 0) = 0 → None
        assert result["worst_case_interval_s"] is None, (
            f"'1000.0' should count as absent; got {result['worst_case_interval_s']}"
        )

    def test_non_numeric_string_counts_as_absent(self):
        """'x' for minimumIntervalMs → lenient reads it as 0 (absent); never raises."""
        content = {
            "collectionScheme": {
                "type": "CONDITION_BASED",
                "conditionExpression": "signal(66) < 1",
                "minimumIntervalMs": "x",
                "postTriggerCollectionDuration": 2000,
            },
            "signalsToCollect": [66],
        }
        result = estimator_groups(content)
        # min=0 (bad), post=2000 → worst = max(0,2000) = 2000 → 2.0 s
        assert result["worst_case_interval_s"] == 2.0, (
            f"'x' for minimumIntervalMs should count as 0; got {result['worst_case_interval_s']}"
        )

    def test_dict_value_counts_as_absent(self):
        """A dict value for postTriggerCollectionDuration → lenient reads it as 0 (absent)."""
        content = {
            "collectionScheme": {
                "type": "CONDITION_BASED",
                "conditionExpression": "signal(66) < 1",
                "minimumIntervalMs": 3000,
                "postTriggerCollectionDuration": {"unit": "ms", "value": 5000},
            },
            "signalsToCollect": [66],
        }
        result = estimator_groups(content)
        # min=3000, post=0 (bad dict) → worst = max(3000, 0) = 3000 → 3.0 s
        assert result["worst_case_interval_s"] == 3.0, (
            f"dict for postTrigger should count as 0; got {result['worst_case_interval_s']}"
        )

    def test_decimal_still_works(self):
        """Decimal values (boto3 DynamoDB) are still accepted correctly."""
        from decimal import Decimal
        content = {
            "collectionScheme": {
                "type": "CONDITION_BASED",
                "conditionExpression": "signal(66) < 1",
                "minimumIntervalMs": Decimal("2000"),
                "postTriggerCollectionDuration": Decimal("1000"),
            },
            "signalsToCollect": [66],
        }
        result = estimator_groups(content)
        assert result["worst_case_interval_s"] == 2.0  # max(2000,1000)/1000

    def test_unreadable_wci_row_still_counts_buffers_in_memory_refusal(self):
        """A row with bad minimumIntervalMs still contributes its signal buffers to memory.

        Named mutant: restoring strict int() raises on '1000.0' → estimator_groups raises
        → endpoint's except catches it and skips the row → buffers don't count → no refusal.
        With the lenient reader the row is processed: worst_case_interval_s=None (absent),
        signal_groups are built normally, and their memory contribution triggers
        SAMPLE_MEMORY_OVER_FWE_LIMIT when the total exceeds 20 MiB.

        146 signals × buffer_size 3000 × 48 bytes/sample = 21,024,000 > 20,971,520 (20 MiB).
        """
        profile = _load_profile()
        # Row with an unreadable minimumIntervalMs ('1000.0') but valid signal groups.
        sig_ids = list(range(1, 147))  # 146 signals
        content = {
            "collectionScheme": {
                "type": "CONDITION_BASED",
                "conditionExpression": "signal(1) < 1",
                "minimumIntervalMs": "1000.0",   # bad: would raise with strict int()
                "signalOptions": {str(sid): {"maxSampleCount": 3000} for sid in sig_ids},
            },
            "signalsToCollect": sig_ids,
        }
        entry = estimator_groups(content)
        # wci is absent (bad field) but signal groups are built correctly
        assert entry["worst_case_interval_s"] is None
        assert len(entry["signal_groups"]) == 146
        # Memory contribution: 146 × 3000 × 48 = 21,024,000 > 20,971,520
        result = _estimate([entry], profile, lake_enabled=True)
        refusal_codes = [r["code"] for r in result["refusals"]]
        assert "SAMPLE_MEMORY_OVER_FWE_LIMIT" in refusal_codes, (
            f"Row with bad wci field must still count its buffers toward memory refusal; "
            f"got refusals={refusal_codes}"
        )


def test_worst_case_interval_default_is_the_validators_constant(monkeypatch):
    """The absent-key default is read from campaign_validation._CONDITION_DEFAULTS, not copied: patching the
    validator's default moves the estimator's (review p51 cycle 2 Suggestion 1)."""
    import campaign_validation
    monkeypatch.setitem(campaign_validation._CONDITION_DEFAULTS, "minimumIntervalMs", 2500)
    content = {"collectionScheme": {"type": "CONDITION_BASED", "conditionExpression": "signal(66) < 1"},
               "signalsToCollect": [66]}
    assert estimator_groups(content)["worst_case_interval_s"] == 2.5
