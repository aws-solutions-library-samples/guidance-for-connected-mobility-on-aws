# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for fwe_collection_estimate.py and sync_fwe_collection_profiles.py.

Mutation log (spec requirement: record mutations tried and that they were caught)
---------------------------------------------------------------------------------
T1.2 original mutations:

1. Cap compare off by one (buffer_size == cap → no refusal vs buffer_size > cap → refusal):
   Mutated: `buf > cap` → `buf >= cap`.
   Effect:  test_cap_exact_no_refusal() FAILED — cap=3000 buffer triggered refusal at 3000.
   Caught:  reverted mutation; test passes only with strict `>`.

2. Lake flag ignored (removed `not lake_enabled` guard):
   Mutated: removed the `if buf > 1 and not lake_enabled` branch.
   Effect:  test_buffer_gt_1_lake_off_triggers_refusal() FAILED — MULTI_SAMPLE_NEEDS_LAKE
            code absent.
   Caught:  reverted; test passes only when lake_enabled=False is checked.

3. 5 KB metering rounded down (ceil → floor in _billed_messages):
   Mutated: `math.ceil(bytes_per_upload / metering_bytes)` → `math.floor(...)`.
   Effect:  test_ceil_on_metering() FAILED — a 5155-byte upload was billed as 1 message
            instead of 2.
   Caught:  reverted; test passes only with ceil.

F1.1 new mutations (review cycle 1 — survived T1.2, now caught):

4. Memory summed per campaign instead of per campaign set
   (mutant resets total_memory_bytes=0 at the start of each campaign):
   Mutated: introduced a per-campaign memory reset so only the last campaign's memory
            was checked against the FWE limit.
   Effect:  test_two_campaign_memory_refusal() FAILED — each campaign alone is under
            20 MiB; together they exceed it; the mutant never saw the combined total.
   Caught:  reverted; test requires the cross-campaign accumulation.

5. PUBLISH_RATE_OVER_LIMIT branch removed:
   Mutated: deleted the `if aggregate_uploads_per_s > iot_max_publishes_per_s` block.
   Effect:  test_publish_rate_warning() FAILED — 101 campaigns at 1 s each give 101
            uploads/s > 100; with the branch gone, no PUBLISH_RATE_OVER_LIMIT warning.
   Caught:  reverted; test requires the branch.

6. BYTES_RATE_OVER_LIMIT branch removed:
   Mutated: deleted the `if aggregate_bytes_per_s > iot_max_bytes_per_s` block.
   Effect:  test_bytes_rate_warning() FAILED — 2 campaigns at 1 s each with
            ~300 KB uploads give ~601 KB/s > 524,288; with the branch gone, no warning.
   Caught:  reverted; test requires the branch.

7. messages_per_day ignores billing (messages_per_day = uploads_per_day × 1):
   Mutated: `messages_per_day = uploads_per_day * billed_msgs` →
            `messages_per_day = uploads_per_day * 1`.
   Effect:  test_messages_per_day_uses_billing() FAILED — continuous at 20 s has
            billed_msgs = ceil(104775 / 5120) = 21; with the mutation,
            aggregate messages_per_day ≈ 437 instead of ≈ 9180.
   Caught:  reverted; test requires billed_msgs multiplier.

8. MB per hour in MiB instead of MB (divided by 1,048,576 instead of 1,000,000):
   Mutated: `/ 1_000_000` → `/ 1_048_576` in mb_per_driving_hour and mb_per_month.
   Effect:  test_d7_numbers_last_mile_continuous() FAILED — continuous at 20 s last-mile
            row should give 18.86 MB/h and 1,374 MB/month (spec § D7); MiB divisor gives
            ~17.98 MB/h and ~1,309 MB/month instead.
   Caught:  reverted; D7 numbers match only with 1,000,000 divisor.

9. SINGLE_PART_OVER_IOT_PAYLOAD refusal removed:
   Mutated: deleted the `if bytes_per_upload > single_part_refusal_threshold` block,
            so very large uploads get a warning only.
   Effect:  test_single_part_refusal_over_boundary() FAILED — 30,838 buffer gives
            524,301 bytes, quarter = 131,076 > 131,072; with branch gone,
            SINGLE_PART_OVER_IOT_PAYLOAD absent from refusals.
   Caught:  reverted; test requires the refusal for uploads above 4 × 131,072.

10. lake_enabled default restored (False → True, re-enabling the default):
    Mutated: re-added `lake_enabled: bool = True` as a default.
    Effect:  test_lake_enabled_is_required() FAILED — calling estimate() without
             lake_enabled raised TypeError with the default removed; with the default
             back the call succeeds and the test expected a TypeError.
    Caught:  reverted; lake_enabled must have no default.

11. signal_key deduplication removed (always additive):
    Mutated: removed the `if sk is not None` branch so keyed groups accumulate
             additively into unkeyed_memory_bytes.
    Effect:  test_signal_key_deduplicates_memory() FAILED — two campaigns sharing
             signal_key "SIG_A" at buf=3000 and buf=2000 would accumulate
             (3000+2000) × 48 = 240,000 bytes instead of max(3000,2000) × 48 = 144,000.
    Caught:  reverted; test checks aggregate fwe_sample_memory_bytes == 144,000.

12. MULTI_SAMPLE_NEEDS_LAKE emitted per group (old behaviour):
    Mutated: removed the `multi_sample_refused` gate so a refusal fires per signal group.
    Effect:  test_multi_sample_needs_lake_once() FAILED — two campaigns each with
             buffer > 1 produced two MULTI_SAMPLE_NEEDS_LAKE entries in refusals;
             the test asserts exactly one.
    Caught:  reverted; gate required for single emission.

F2.1 new mutations (review cycle 2 — now caught):

13. Single-part header divided by 4 instead of kept per part:
    Mutated: `header // (2 ** split_limit)` in place of `header` in the part_size formula,
             so part = header/4 + ceil(n/4) × wire_bytes.
    Effect:  test_single_part_refusal_at_new_over_boundary() FAILED — n=29113 at 30 s:
             mutant part = 13 + 7279×18 = 131035 ≤ 131072, no refusal fires.
             Correct: 55 + 7279×18 = 131077 > 131072, refusal fires.
    Caught:  reverted; full header must remain in every part.

14. aggregate_messages_per_day ignores billing (adds uploads, not messages):
    Mutated: `aggregate_messages_per_day += uploads_per_day` instead of `+= messages_per_day`.
    Effect:  test_aggregate_two_campaigns_pinned_values() FAILED — messages_per_day becomes
             ≈ 728.6 (sum of uploads) instead of ≈ 9471.8 (upload × billed_msgs sum).
    Caught:  reverted; billing multiplier must be applied before accumulation.

15. aggregate bytes_per_day doubled:
    Mutated: `aggregate_bytes_per_day += 2 * bytes_per_day`.
    Effect:  test_aggregate_two_campaigns_pinned_values() FAILED — agg_mb_per_hour
             becomes ≈ 37.83 instead of ≈ 18.92.
    Caught:  reverted; bytes must be accumulated 1×, not 2×.

16. agg_mb_per_month over 31 days:
    Mutated: `agg_mb_per_month = aggregate_bytes_per_day * 31 / 1_000_000`.
    Effect:  test_aggregate_two_campaigns_pinned_values() FAILED — 1424.0 instead of 1378.3.
    Caught:  reverted; 30-day month required.

17. agg_mb_per_hour in MiB (divided by 1,048,576):
    Mutated: `agg_mb_per_hour = aggregate_bytes_per_day / driving_hours_per_day / 1_048_576`.
    Effect:  test_aggregate_two_campaigns_pinned_values() FAILED — 18.04 instead of 18.92.
    Caught:  reverted; 1,000,000 divisor required.

18. buf <= 0 guard weakened to buf < 0 (buffer_size=0 accepted):
    Mutated: `if buf < 0` instead of `if buf <= 0` in the per-group validation.
    Effect:  test_zero_buffer_raises() FAILED — buffer_size=0 no longer raises ValueError.
    Caught:  reverted; zero buffer must be rejected.

19. relative_time_ms not zigzag-encoded in _part_wire_bytes (architect, after F2.1):
    Mutated: `return 13 + _varint_len(window_ms) + 2` (plain varint of the window).
    Effect:  test_part_wire_bytes_zigzag_bands() FAILED — a 9 s window gives 17 B instead of 18 B,
             and a 1,049 s window 18 B instead of 19 B (sint64 is zigzag: w ms costs varint_len(2w - 1)).
    Caught:  reverted; zigzag required.

20. Event-triggered single-part bound back to 18 B (15 s window assumed; review cycle 3 W1):
    Mutated: `_part_wire_bytes(None)` returns 18.
    Effect:  test_part_wire_bytes_zigzag_bands() and test_event_campaign_whole_buffer_refused() FAILED —
             10 signals × buffer 2,900 (n = 29,000) give 55 + 7,250 × 18 = 130,555 B, no refusal, while FWE
             drops every quarter (~134.6-135.7 KB with 19 B samples older than 17.5 min).
    Caught:  reverted; 19 B for event campaigns.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_LAMBDA_DIR = _REPO_ROOT / "services" / "data_processing" / "lambda"
_SCRIPTS_DIR = _REPO_ROOT / "deployment" / "scripts"

# Put the lambda dir on sys.path so we can import fwe_collection_estimate directly.
if str(_LAMBDA_DIR) not in sys.path:
    sys.path.insert(0, str(_LAMBDA_DIR))

from fwe_collection_estimate import estimate, load_profile_data  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def profile_data():
    return load_profile_data(_LAMBDA_DIR / "fwe_collection_profiles.json")


def _continuous_groups_at(upload_s: int) -> list[dict]:
    """Scale continuous-profile signal groups to *upload_s* seconds."""
    rates = [(22, 100), (6, 200), (21, 500), (12, 1000), (4, 2000), (10, 5000)]
    return [
        {"count": c, "buffer_size": upload_s * 1000 // cycle_ms}
        for c, cycle_ms in rates
    ]


def _campaign_continuous(upload_s: int) -> dict:
    return {
        "signal_groups": _continuous_groups_at(upload_s),
        "upload_interval_s": upload_s,
    }


def _campaign_event_capture() -> dict:
    return {
        "signal_groups": [{"count": 22, "buffer_size": 150}],
        "upload_interval_s": None,  # event-triggered
    }


# ---------------------------------------------------------------------------
# Upload size tests (spec Accept 5, item 1)
# ---------------------------------------------------------------------------


class TestUploadSizes:
    def test_continuous_20s_under_iot_limit(self, profile_data):
        """Continuous at 20 s: ~6160 samples × 17 bytes = ~104.8 KB < 131072."""
        result = estimate(
            [_campaign_continuous(20)], profile_data,
            driving_hours_per_day=8.0, lake_enabled=True,
        )
        stat = result["per_campaign"][0]

        assert stat["samples_per_upload"] == 6160
        assert stat["bytes_per_upload"] < 131072

        codes = [w["code"] for w in result["warnings"]]
        assert "UPLOAD_OVER_IOT_PAYLOAD" not in codes

    def test_continuous_30s_triggers_warning(self, profile_data):
        """Continuous at 30 s: ~9240 samples × 17 bytes ≈ 157 KB > 131072 → warning."""
        result = estimate(
            [_campaign_continuous(30)], profile_data,
            driving_hours_per_day=8.0, lake_enabled=True,
        )
        stat = result["per_campaign"][0]

        assert stat["samples_per_upload"] == 9240
        assert stat["bytes_per_upload"] > 131072

        codes = [w["code"] for w in result["warnings"]]
        assert "UPLOAD_OVER_IOT_PAYLOAD" in codes

        refusal_codes = [r["code"] for r in result["refusals"]]
        assert "UPLOAD_OVER_IOT_PAYLOAD" not in refusal_codes

    def test_event_capture_approx_56kb(self, profile_data):
        """Event capture: 22 × 150 = 3300 samples × 17 bytes ≈ 56 KB."""
        result = estimate(
            [_campaign_event_capture()], profile_data,
            driving_hours_per_day=8.0, lake_enabled=True,
        )
        stat = result["per_campaign"][0]

        assert stat["samples_per_upload"] == 3300
        assert 55_000 <= stat["bytes_per_upload"] <= 57_000

        assert stat["uploads_per_day"] is None
        assert stat["mb_per_driving_hour"] is None


# ---------------------------------------------------------------------------
# Refusal: cap (spec Accept 5, item 2)
# ---------------------------------------------------------------------------


class TestCapRefusal:
    def test_cap_exact_no_refusal(self, profile_data):
        """buffer_size == cap (3000) → no SAMPLE_BUFFER_OVER_CAP (strictly greater-than check)."""
        result = estimate(
            [{"signal_groups": [{"count": 1, "buffer_size": 3000}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        codes = [r["code"] for r in result["refusals"]]
        assert "SAMPLE_BUFFER_OVER_CAP" not in codes

    def test_cap_over_triggers_refusal(self, profile_data):
        """buffer_size == 3001 → SAMPLE_BUFFER_OVER_CAP."""
        result = estimate(
            [{"signal_groups": [{"count": 1, "buffer_size": 3001}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        codes = [r["code"] for r in result["refusals"]]
        assert "SAMPLE_BUFFER_OVER_CAP" in codes


# ---------------------------------------------------------------------------
# Refusal: 20 MiB FWE memory (spec Accept 5, item 3)
# ---------------------------------------------------------------------------

# FWE limit = 20 × 1024 × 1024 = 20,971,520 bytes; 48 bytes/sample in memory.
# 146 × 3000 × 48 = 21,024,000 > 20,971,520 (triggers); 145 × 3000 × 48 = 20,880,000 (safe).
_OVER_MEMORY_CAMPAIGN = {
    "signal_groups": [{"count": 146, "buffer_size": 3000}],
    "upload_interval_s": 30,
}
_UNDER_MEMORY_CAMPAIGN = {
    "signal_groups": [{"count": 145, "buffer_size": 3000}],
    "upload_interval_s": 30,
}


class TestFweMemoryRefusal:
    def test_over_limit_triggers_refusal(self, profile_data):
        """146 signals × 3000 buffer × 48 bytes = 21,024,000 > 20,971,520 → refusal."""
        result = estimate([_OVER_MEMORY_CAMPAIGN], profile_data,
                          driving_hours_per_day=8.0, lake_enabled=True)
        codes = [r["code"] for r in result["refusals"]]
        assert "SAMPLE_MEMORY_OVER_FWE_LIMIT" in codes

    def test_under_limit_no_refusal(self, profile_data):
        """145 signals × 3000 buffer × 48 bytes = 20,880,000 ≤ 20,971,520 → no refusal."""
        result = estimate([_UNDER_MEMORY_CAMPAIGN], profile_data,
                          driving_hours_per_day=8.0, lake_enabled=True)
        codes = [r["code"] for r in result["refusals"]]
        assert "SAMPLE_MEMORY_OVER_FWE_LIMIT" not in codes

    def test_two_campaign_memory_refusal(self, profile_data):
        """Two campaigns each under 20 MiB; together over 20 MiB → refusal.

        Mutation 4: a mutant that resets the memory counter per campaign would see
        only the last campaign (10,512,000 bytes < 20,971,520) and pass with no refusal.
        Correct code accumulates across all campaigns: 2 × 10,512,000 = 21,024,000 > limit.
        """
        # 73 × 3000 × 48 = 10,512,000 < 20,971,520 (each campaign alone is safe)
        # 2 × 10,512,000 = 21,024,000 > 20,971,520 (together they exceed the limit)
        single_campaign = {
            "signal_groups": [{"count": 73, "buffer_size": 3000}],
            "upload_interval_s": 30,
        }
        result = estimate(
            [single_campaign, single_campaign], profile_data,
            driving_hours_per_day=8.0, lake_enabled=True,
        )
        codes = [r["code"] for r in result["refusals"]]
        assert "SAMPLE_MEMORY_OVER_FWE_LIMIT" in codes, (
            "Memory check must accumulate across all campaigns, not reset per campaign."
        )

    def test_two_campaign_each_under_no_memory_refusal(self, profile_data):
        """Two separate campaigns each well under 20 MiB → no memory refusal."""
        small = {
            "signal_groups": [{"count": 10, "buffer_size": 100}],
            "upload_interval_s": 30,
        }
        result = estimate(
            [small, small], profile_data,
            driving_hours_per_day=8.0, lake_enabled=True,
        )
        codes = [r["code"] for r in result["refusals"]]
        assert "SAMPLE_MEMORY_OVER_FWE_LIMIT" not in codes


# ---------------------------------------------------------------------------
# Refusal: multi-sample needs lake (spec Accept 5, item 4)
# ---------------------------------------------------------------------------


class TestMultiSampleNeedsLake:
    def test_buffer_gt_1_lake_off_triggers_refusal(self, profile_data):
        """buffer_size=2, lake disabled → MULTI_SAMPLE_NEEDS_LAKE."""
        result = estimate(
            [{"signal_groups": [{"count": 1, "buffer_size": 2}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=False,
        )
        codes = [r["code"] for r in result["refusals"]]
        assert "MULTI_SAMPLE_NEEDS_LAKE" in codes

    def test_buffer_gt_1_lake_on_no_refusal(self, profile_data):
        """buffer_size=2, lake enabled → no MULTI_SAMPLE_NEEDS_LAKE."""
        result = estimate(
            [{"signal_groups": [{"count": 1, "buffer_size": 2}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        codes = [r["code"] for r in result["refusals"]]
        assert "MULTI_SAMPLE_NEEDS_LAKE" not in codes

    def test_buffer_1_lake_off_no_refusal(self, profile_data):
        """buffer_size=1, lake disabled → no MULTI_SAMPLE_NEEDS_LAKE."""
        result = estimate(
            [{"signal_groups": [{"count": 5, "buffer_size": 1}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=False,
        )
        codes = [r["code"] for r in result["refusals"]]
        assert "MULTI_SAMPLE_NEEDS_LAKE" not in codes

    def test_multi_sample_needs_lake_once(self, profile_data):
        """Two campaigns each with buffer > 1, lake disabled → exactly one MULTI_SAMPLE_NEEDS_LAKE.

        Mutation 12: without the multi_sample_refused gate, two campaigns each emit
        the refusal, producing two entries.
        """
        camp = {"signal_groups": [{"count": 1, "buffer_size": 2}], "upload_interval_s": 30}
        result = estimate(
            [camp, camp], profile_data,
            driving_hours_per_day=1.0, lake_enabled=False,
        )
        multi_refusals = [r for r in result["refusals"] if r["code"] == "MULTI_SAMPLE_NEEDS_LAKE"]
        assert len(multi_refusals) == 1, (
            f"Expected exactly one MULTI_SAMPLE_NEEDS_LAKE, got {len(multi_refusals)}"
        )


# ---------------------------------------------------------------------------
# Refusal: SINGLE_PART_OVER_IOT_PAYLOAD (Critical 1; boundary tests)
# ---------------------------------------------------------------------------
#
# The correct per-part size is: header + ceil(n / 2^limit) × wire_bytes
# where wire_bytes = 13 + varint_len(zigzag(upload_window_ms)) + 2; zigzag(w) = 2w - 1 (sint64).
# FWE keeps the header in every part; only captured_signals are moved by splitVehicleData.
#
# For upload_interval_s=30, wire_bytes = 13 + varint_len(59999) + 2 = 13 + 3 + 2 = 18.
# Boundary: header + ceil(n/4) × 18 ≤ 131072
#   → ceil(n/4) ≤ (131072 - 55) / 18 = 7278.7... → ceil(n/4) ≤ 7278
#   → n ≤ 4 × 7278 = 29112 (no refusal); n ≥ 29113 (refusal).
#
# Old code used bytes_per_upload / 4 > iot_payload_bytes, ignoring the per-part header.
# buf=30837 at 30 s (old "under boundary"): new part = 55+7710×18=138835 > 131072 → refusal.
# Mutation 13: header ÷ 4 → 13 instead of 55.
#   For n=29113: mutant part = 13+7279×18=131035 ≤ 131072, no refusal → caught.


class TestSinglePartRefusal:
    def test_single_part_refusal_under_boundary_old_value_now_refuses(self, profile_data):
        """buf=30837 at 30 s is now ABOVE the correct refusal boundary.

        Old code (bytes/4 > limit) considered 30837×17+55=524,284 ≤ 524,288 safe.
        Correct code: wire_bytes=18, part=55+ceil(30837/4)×18=55+7710×18=138,835>131,072 → refuse.

        This test was flipped in cycle 2 (review.md § Warning 1 "flip the under-boundary
        case").  It now asserts that SINGLE_PART_OVER_IOT_PAYLOAD IS present.
        """
        result = estimate(
            [{"signal_groups": [{"count": 1, "buffer_size": 30837}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        refusal_codes = [r["code"] for r in result["refusals"]]
        warning_codes = [w["code"] for w in result["warnings"]]
        assert "SINGLE_PART_OVER_IOT_PAYLOAD" in refusal_codes, (
            "buf=30837 at 30 s: part=138,835>131,072; must trigger SINGLE_PART refusal "
            "(old code was wrong; correct formula keeps header in every part)"
        )
        assert "UPLOAD_OVER_IOT_PAYLOAD" not in warning_codes, (
            "refusal must subsume the upload-over-payload warning"
        )

    def test_single_part_refusal_at_new_under_boundary(self, profile_data):
        """n=29112 at 30 s is just under the correct refusal boundary.

        wire_bytes=18, part=55+ceil(29112/4)×18=55+7278×18=131,059 ≤ 131,072 → no refusal.
        Still over the IoT payload limit (494,959>131,072) → UPLOAD_OVER_IOT_PAYLOAD fires.

        Mutation 13: with header÷4 instead of full header:
          mutant part = 13+7278×18=131,017 ≤ 131,072 → still no refusal, test still passes
          BUT the over-boundary test (n=29113) catches the mutation.
        """
        result = estimate(
            [{"signal_groups": [{"count": 1, "buffer_size": 29112}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        refusal_codes = [r["code"] for r in result["refusals"]]
        warning_codes = [w["code"] for w in result["warnings"]]
        assert "SINGLE_PART_OVER_IOT_PAYLOAD" not in refusal_codes, (
            "n=29112 at 30 s: part=131,059≤131,072; must NOT trigger SINGLE_PART refusal"
        )
        assert "UPLOAD_OVER_IOT_PAYLOAD" in warning_codes, (
            "494,959>131,072: must still warn about oversized upload"
        )

    def test_single_part_refusal_at_new_over_boundary(self, profile_data):
        """n=29113 at 30 s is just over the correct refusal boundary.

        wire_bytes=18, part=55+ceil(29113/4)×18=55+7279×18=131,077>131,072 → refusal.

        Mutation 13 (header ÷ 4): mutant part=13+7279×18=131,035 ≤ 131,072 → no refusal.
        → Mutation caught here.
        """
        result = estimate(
            [{"signal_groups": [{"count": 1, "buffer_size": 29113}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        refusal_codes = [r["code"] for r in result["refusals"]]
        assert "SINGLE_PART_OVER_IOT_PAYLOAD" in refusal_codes, (
            "n=29113 at 30 s: part=131,077>131,072; must trigger SINGLE_PART refusal. "
            "Mutation 13 (header÷4) gives 131,035 ≤ 131,072 and survives without this test."
        )

    def test_single_part_refusal_30000_samples_at_30s(self, profile_data):
        """30,000 samples in a 30 s upload: FWE drops all four quarters.

        wire_bytes=18, part=55+ceil(30000/4)×18=55+7500×18=135,055>131,072 → refusal.
        Old code: 30000×17+55=510,055≤524,288 → warning only (wrong).
        count=10, buffer_size=3000 (at cap) avoids SAMPLE_BUFFER_OVER_CAP.
        """
        result = estimate(
            [{"signal_groups": [{"count": 10, "buffer_size": 3000}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        refusal_codes = [r["code"] for r in result["refusals"]]
        assert "SINGLE_PART_OVER_IOT_PAYLOAD" in refusal_codes, (
            "30,000 samples at 30 s: quarter=135,055>131,072; FWE drops all parts; must refuse. "
            "Old code gave only a warning because it used bytes/4 without the per-part header."
        )

    def test_single_part_refusal_over_boundary(self, profile_data):
        """Bytes > 4 × 131,072 → SINGLE_PART_OVER_IOT_PAYLOAD refusal.

        buf=30838: 30838×17+55=524,301 > 524,288; wire_bytes=18, part=138,835>131,072.
        FWE would drop the payload after 2 halvings.

        Mutation 9: with the SINGLE_PART branch removed, only a warning fires.
        """
        result = estimate(
            [{"signal_groups": [{"count": 1, "buffer_size": 30838}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        refusal_codes = [r["code"] for r in result["refusals"]]
        assert "SINGLE_PART_OVER_IOT_PAYLOAD" in refusal_codes, (
            "524,301 > 524,288: quarter > 131,072; FWE drops payload; must refuse"
        )

    def test_single_part_refusal_no_warning(self, profile_data):
        """When SINGLE_PART refusal fires, UPLOAD_OVER_IOT_PAYLOAD warning must NOT also fire.

        The refusal subsumes the warning to avoid a confusing dual signal.
        """
        result = estimate(
            [{"signal_groups": [{"count": 1, "buffer_size": 30838}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        warning_codes = [w["code"] for w in result["warnings"]]
        assert "UPLOAD_OVER_IOT_PAYLOAD" not in warning_codes


# ---------------------------------------------------------------------------
# lake_enabled is required (Warning 1)
# ---------------------------------------------------------------------------


class TestLakeEnabledRequired:
    def test_lake_enabled_is_required(self, profile_data):
        """estimate() without lake_enabled raises TypeError.

        Mutation 10: re-adding `lake_enabled: bool = True` makes this test fail because
        the call succeeds instead of raising.
        """
        with pytest.raises(TypeError):
            estimate(  # type: ignore[call-arg]
                [{"signal_groups": [{"count": 1, "buffer_size": 1}], "upload_interval_s": 30}],
                profile_data,
                driving_hours_per_day=1.0,
            )


# ---------------------------------------------------------------------------
# Rate warnings (Warning 2 — survived mutations 5 & 6)
# ---------------------------------------------------------------------------


class TestRateWarnings:
    def test_publish_rate_warning(self, profile_data):
        """101 campaigns × 1 upload/s each = 101/s > 100 limit → PUBLISH_RATE_OVER_LIMIT.

        Mutation 5: with the PUBLISH_RATE branch removed no warning fires.
        """
        camp = {"signal_groups": [{"count": 1, "buffer_size": 1}], "upload_interval_s": 1}
        result = estimate(
            [camp] * 101, profile_data,
            driving_hours_per_day=1.0, lake_enabled=True,
        )
        warning_codes = [w["code"] for w in result["warnings"]]
        assert "PUBLISH_RATE_OVER_LIMIT" in warning_codes, (
            "101 uploads/s must trigger PUBLISH_RATE_OVER_LIMIT"
        )

    def test_no_publish_rate_warning_at_limit(self, profile_data):
        """100 campaigns × 1 upload/s = exactly 100/s → no PUBLISH_RATE warning."""
        camp = {"signal_groups": [{"count": 1, "buffer_size": 1}], "upload_interval_s": 1}
        result = estimate(
            [camp] * 100, profile_data,
            driving_hours_per_day=1.0, lake_enabled=True,
        )
        warning_codes = [w["code"] for w in result["warnings"]]
        assert "PUBLISH_RATE_OVER_LIMIT" not in warning_codes

    def test_bytes_rate_warning(self, profile_data):
        """2 campaigns × ~301 KB/upload at 1 s interval = ~602 KB/s > 524,288 → BYTES_RATE.

        count=100, buffer=177: bytes = 100×177×17+55 = 300,955
        2 × 300,955 / 1 s = 601,910 B/s > 524,288.
        300,955 / 4 = 75,239 < 131,072 → no SINGLE_PART refusal.

        Mutation 6: with the BYTES_RATE branch removed no warning fires.
        """
        camp = {
            "signal_groups": [{"count": 100, "buffer_size": 177}],
            "upload_interval_s": 1,
        }
        result = estimate(
            [camp, camp], profile_data,
            driving_hours_per_day=1.0, lake_enabled=True,
        )
        warning_codes = [w["code"] for w in result["warnings"]]
        assert "BYTES_RATE_OVER_LIMIT" in warning_codes, (
            "601,910 B/s must trigger BYTES_RATE_OVER_LIMIT"
        )
        refusal_codes = [r["code"] for r in result["refusals"]]
        assert "SINGLE_PART_OVER_IOT_PAYLOAD" not in refusal_codes


# ---------------------------------------------------------------------------
# messages_per_day uses billing multiplier (mutation 7)
# ---------------------------------------------------------------------------


class TestMessagesPerDay:
    def test_messages_per_day_uses_billing(self, profile_data):
        """messages_per_day = uploads_per_day × billed_messages (not 1 per upload).

        Continuous at 20 s: bytes = 6160×17+55 = 104,775; billed = ceil(104775/5120) = 21.
        Last-mile driving: 72.86 h/month = 72.86/30 h/day.
        uploads_per_day = (72.86/30) × (3600/20) = 2.4287 × 180 = 437.16.
        messages_per_day = 437.16 × 21 ≈ 9,180.

        Mutation 7: `messages_per_day = uploads_per_day × 1` gives ≈ 437,
        failing the assert that messages_per_day ≈ 21 × uploads_per_day.
        """
        hours_per_day = 72.86 / 30
        result = estimate(
            [_campaign_continuous(20)], profile_data,
            driving_hours_per_day=hours_per_day, lake_enabled=True,
        )
        camp = result["per_campaign"][0]
        billed = camp["billed_messages_per_upload"]
        assert billed == 21, f"Expected billed_msgs=21, got {billed}"
        assert camp["messages_per_day"] is not None
        # messages_per_day should be ≈ uploads_per_day × 21, not uploads_per_day × 1
        assert abs(camp["messages_per_day"] - camp["uploads_per_day"] * billed) < 1e-6


# ---------------------------------------------------------------------------
# D7 numbers (spec § D7) — mutation 8
# ---------------------------------------------------------------------------


class TestD7Numbers:
    def test_d7_numbers_last_mile_continuous(self, profile_data):
        """Spec § D7: continuous at 20 s on last-mile row → 18.86 MB/h, 1,374 MB/month.

        Computation:
          bytes_per_upload = 6160×17+55 = 104,775
          uploads_per_hour = 3600/20 = 180
          MB/h = 104,775 × 180 / 1,000,000 = 18.8595 ≈ 18.86
          driving_hours/month (last-mile) = 72.86
          MB/month = MB/h × 72.86 = 18.8595 × 72.86 ≈ 1,374

        Mutation 8: dividing by 1,048,576 gives ~17.98 MB/h and ~1,309 MB/month,
        both outside the 0.1 tolerance.
        """
        last_mile_hpm = profile_data["driving_hours_per_month"]["demo-lastmile-delivery"]
        hours_per_day = last_mile_hpm / 30.0
        result = estimate(
            [_campaign_continuous(20)], profile_data,
            driving_hours_per_day=hours_per_day, lake_enabled=True,
        )
        camp = result["per_campaign"][0]
        assert camp["mb_per_driving_hour"] is not None
        assert abs(camp["mb_per_driving_hour"] - 18.86) < 0.01, (
            f"Expected ~18.86 MB/h, got {camp['mb_per_driving_hour']:.4f}"
        )
        assert abs(camp["mb_per_month"] - 1374) < 1.0, (
            f"Expected ~1374 MB/month, got {camp['mb_per_month']:.1f}"
        )


# ---------------------------------------------------------------------------
# signal_key deduplication across campaigns (Warning 2 fix)
# ---------------------------------------------------------------------------


class TestSignalKeyDeduplication:
    def test_signal_key_deduplicates_memory(self, profile_data):
        """Two campaigns referencing the same signal_key count once at max buffer.

        Campaign 1: signal_key="SIG_A", buf=3000 → would add 1×3000×48 = 144,000 bytes.
        Campaign 2: signal_key="SIG_A", buf=2000 → would add 1×2000×48 = 96,000 bytes.
        Additive total: 240,000 bytes.
        Deduplicated (FWE cpp:52-57 std::max): max(3000,2000) × 48 = 144,000 bytes.

        Mutation 11: removing signal_key dedup makes both campaigns additive,
        giving 240,000 instead of 144,000.
        """
        camp1 = {
            "signal_groups": [{"count": 1, "buffer_size": 3000, "signal_key": "SIG_A:0"}],
            "upload_interval_s": 30,
        }
        camp2 = {
            "signal_groups": [{"count": 1, "buffer_size": 2000, "signal_key": "SIG_A:0"}],
            "upload_interval_s": 30,
        }
        result = estimate(
            [camp1, camp2], profile_data,
            driving_hours_per_day=1.0, lake_enabled=True,
        )
        expected_bytes = 1 * 3000 * 48  # max(3000, 2000) × 48
        assert result["aggregate"]["fwe_sample_memory_bytes"] == expected_bytes, (
            f"Expected deduplicated memory {expected_bytes}, "
            f"got {result['aggregate']['fwe_sample_memory_bytes']}"
        )

    def test_unkeyed_groups_are_additive(self, profile_data):
        """Groups without signal_key are summed (conservative upper bound)."""
        camp1 = {
            "signal_groups": [{"count": 10, "buffer_size": 100}],
            "upload_interval_s": 30,
        }
        camp2 = {
            "signal_groups": [{"count": 10, "buffer_size": 100}],
            "upload_interval_s": 30,
        }
        result = estimate(
            [camp1, camp2], profile_data,
            driving_hours_per_day=1.0, lake_enabled=True,
        )
        expected_bytes = 2 * 10 * 100 * 48
        assert result["aggregate"]["fwe_sample_memory_bytes"] == expected_bytes

    def test_mixed_keyed_and_unkeyed(self, profile_data):
        """Keyed groups deduplicate; unkeyed groups add; combined total is correct."""
        camp1 = {
            "signal_groups": [
                {"count": 1, "buffer_size": 200, "signal_key": "SIG_X:10"},  # keyed
                {"count": 5, "buffer_size": 50},  # unkeyed
            ],
            "upload_interval_s": 30,
        }
        camp2 = {
            "signal_groups": [
                {"count": 1, "buffer_size": 300, "signal_key": "SIG_X:10"},  # same key, larger buf
                {"count": 3, "buffer_size": 50},  # unkeyed
            ],
            "upload_interval_s": 30,
        }
        result = estimate(
            [camp1, camp2], profile_data,
            driving_hours_per_day=1.0, lake_enabled=True,
        )
        # Keyed: max(200, 300) × 48 = 14,400
        # Unkeyed: (5×50 + 3×50) × 48 = 400 × 48 = 19,200
        expected = 1 * 300 * 48 + (5 * 50 + 3 * 50) * 48
        assert result["aggregate"]["fwe_sample_memory_bytes"] == expected


# ---------------------------------------------------------------------------
# fleet_type parameter
# ---------------------------------------------------------------------------


class TestFleetType:
    def test_fleet_type_sets_driving_hours(self, profile_data):
        """fleet_type parameter reads driving_hours_per_month and divides by 30."""
        last_mile_hpm = profile_data["driving_hours_per_month"]["demo-lastmile-delivery"]
        expected_hpd = last_mile_hpm / 30.0

        result_ft = estimate(
            [_campaign_continuous(20)], profile_data,
            fleet_type="demo-lastmile-delivery", lake_enabled=True,
        )
        result_explicit = estimate(
            [_campaign_continuous(20)], profile_data,
            driving_hours_per_day=expected_hpd, lake_enabled=True,
        )
        camp_ft = result_ft["per_campaign"][0]
        camp_ex = result_explicit["per_campaign"][0]
        assert abs(camp_ft["mb_per_month"] - camp_ex["mb_per_month"]) < 1e-6

    def test_explicit_hpd_overrides_fleet_type(self, profile_data):
        """When driving_hours_per_day is provided, fleet_type is ignored."""
        result = estimate(
            [_campaign_continuous(20)], profile_data,
            driving_hours_per_day=5.0,
            fleet_type="demo-lastmile-delivery",
            lake_enabled=True,
        )
        # With explicit 5.0 h/day: mb_per_month = 104775 × 180 × 5.0 × 30 / 1_000_000
        expected_mb_month = 104_775 * 180 * 5.0 * 30 / 1_000_000
        camp = result["per_campaign"][0]
        assert abs(camp["mb_per_month"] - expected_mb_month) < 1.0


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------


class TestInputValidation:
    def test_zero_upload_interval_raises(self, profile_data):
        with pytest.raises(ValueError, match="upload_interval_s"):
            estimate(
                [{"signal_groups": [{"count": 1, "buffer_size": 1}], "upload_interval_s": 0}],
                profile_data,
                driving_hours_per_day=1.0,
                lake_enabled=True,
            )

    def test_negative_upload_interval_raises(self, profile_data):
        with pytest.raises(ValueError, match="upload_interval_s"):
            estimate(
                [{"signal_groups": [{"count": 1, "buffer_size": 1}], "upload_interval_s": -1}],
                profile_data,
                driving_hours_per_day=1.0,
                lake_enabled=True,
            )

    def test_zero_count_raises(self, profile_data):
        with pytest.raises(ValueError, match="count"):
            estimate(
                [{"signal_groups": [{"count": 0, "buffer_size": 1}], "upload_interval_s": 30}],
                profile_data,
                driving_hours_per_day=1.0,
                lake_enabled=True,
            )

    def test_negative_buffer_raises(self, profile_data):
        with pytest.raises(ValueError, match="buffer_size"):
            estimate(
                [{"signal_groups": [{"count": 1, "buffer_size": -1}], "upload_interval_s": 30}],
                profile_data,
                driving_hours_per_day=1.0,
                lake_enabled=True,
            )


# ---------------------------------------------------------------------------
# Metering rounds up (mutation 3)
# ---------------------------------------------------------------------------


class TestMeteringRoundsUp:
    def test_ceil_on_metering(self, profile_data):
        """A 5155-byte upload bills as 2 messages (ceil), not 1 (floor)."""
        # 300 samples × 17 + 55 = 5155 bytes → ceil(5155/5120) = 2
        result = estimate(
            [{"signal_groups": [{"count": 1, "buffer_size": 300}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        stat = result["per_campaign"][0]
        assert stat["bytes_per_upload"] > 5120
        assert stat["billed_messages_per_upload"] == 2

    def test_exact_multiple_bills_as_one(self, profile_data):
        """An upload ≤ 5120 bytes bills as 1 message."""
        result = estimate(
            [{"signal_groups": [{"count": 1, "buffer_size": 1}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        stat = result["per_campaign"][0]
        assert stat["bytes_per_upload"] <= 5120
        assert stat["billed_messages_per_upload"] == 1


# ---------------------------------------------------------------------------
# FWE constant cross-checks
# ---------------------------------------------------------------------------


class TestFweConstants:
    def test_bytes_per_sample_wire_is_17(self, profile_data):
        assert profile_data["constants"]["bytes_per_sample_wire"] == 17

    def test_bytes_per_sample_memory_is_48(self, profile_data):
        assert profile_data["constants"]["bytes_per_sample_memory"] == 48

    def test_fwe_memory_limit_is_20_mib(self, profile_data):
        assert profile_data["limits"]["fwe_sample_memory_bytes"] == 20 * 1024 * 1024

    def test_iot_payload_limit_is_128_kib(self, profile_data):
        assert profile_data["limits"]["iot_payload_bytes"] == 128 * 1024

    def test_split_recursion_limit_is_2(self, profile_data):
        """UPLOAD_PROTO_RECURSION_LIMIT from TelemetryDataSender.h:98."""
        assert profile_data["constants"]["fwe"]["upload_split_recursion_limit"] == 2


# ---------------------------------------------------------------------------
# Profile presence
# ---------------------------------------------------------------------------


class TestProfilesPresent:
    def test_all_three_profiles_present(self, profile_data):
        profiles = profile_data["profiles"]
        assert "routine" in profiles
        assert "event_capture" in profiles
        assert "continuous" in profiles

    def test_continuous_has_six_rate_groups(self, profile_data):
        groups = profile_data["profiles"]["continuous"]["signal_groups"]
        assert len(groups) == 6

    def test_stress_driving_hours_is_10(self, profile_data):
        assert profile_data["stress_driving_hours_per_day"] == 10


# ---------------------------------------------------------------------------
# Driving hours by fleet type
# ---------------------------------------------------------------------------


class TestDrivingHoursComputed:
    def test_all_four_fleet_types_present(self, profile_data):
        hours = profile_data["driving_hours_per_month"]
        for ft in (
            "demo-lastmile-delivery",
            "demo-field-service",
            "demo-city-public",
            "demo-rental-carshare",
        ):
            assert ft in hours, f"Missing fleet type: {ft}"
            assert hours[ft] > 0

    def test_lastmile_is_heaviest(self, profile_data):
        hours = profile_data["driving_hours_per_month"]
        assert hours["demo-lastmile-delivery"] == max(hours.values())


# ---------------------------------------------------------------------------
# JSON parity with YAML (spec Accept 5, item 5)
# ---------------------------------------------------------------------------


class TestJsonParityWithYaml:
    def test_check_mode_exits_zero(self):
        """sync_fwe_collection_profiles.py --check must exit 0 when JSON is current."""
        result = subprocess.run(
            [sys.executable, str(_SCRIPTS_DIR / "sync_fwe_collection_profiles.py"), "--check"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"--check exited {result.returncode}:\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )

    def test_stale_json_exits_one(self, tmp_path):
        """--check exits 1 when the JSON does not match the YAML."""
        import importlib
        import importlib.util as _util

        spec = _util.spec_from_file_location(
            "sync_script", str(_SCRIPTS_DIR / "sync_fwe_collection_profiles.py")
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with open(mod._JSON_PATH) as fh:
            good = json.load(fh)

        stale = dict(good)
        stale["constants"] = dict(good["constants"])
        stale["constants"]["bytes_per_sample_wire"] = 999  # wrong

        stale_path = tmp_path / "fwe_collection_profiles.json"
        with open(stale_path, "w") as fh:
            json.dump(stale, fh, indent=2)
            fh.write("\n")

        orig = mod._JSON_PATH
        mod._JSON_PATH = stale_path
        try:
            rc = mod.main(["--check"])
        finally:
            mod._JSON_PATH = orig

        assert rc == 1, f"Expected exit 1 for stale JSON, got {rc}"


# ---------------------------------------------------------------------------
# Warning 2 (cycle 2): keyed-group count validation and lake_enabled type check
# ---------------------------------------------------------------------------


class TestKeyedGroupValidation:
    def test_signal_key_with_count_gt_1_raises(self, profile_data):
        """signal_key identifies exactly one physical signal; count must be 1.

        A keyed group with count=146 counted as 1 × buffer_size in memory,
        but the caller may intend 146 signals — a silent ~146× under-count.
        Fix: raise ValueError so T8.2 is forced to send one entry per signal.
        """
        with pytest.raises(ValueError, match="count"):
            estimate(
                [
                    {
                        "signal_groups": [
                            {"count": 146, "buffer_size": 3000, "signal_key": "grp:100"}
                        ],
                        "upload_interval_s": 30,
                    }
                ],
                profile_data,
                driving_hours_per_day=1.0,
                lake_enabled=True,
            )

    def test_signal_key_count_1_is_accepted(self, profile_data):
        """signal_key with count=1 must not raise."""
        result = estimate(
            [
                {
                    "signal_groups": [
                        {"count": 1, "buffer_size": 3000, "signal_key": "SIG:0"}
                    ],
                    "upload_interval_s": 30,
                }
            ],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        # Should not raise; memory = 1 × 3000 × 48 = 144,000 B
        assert result["aggregate"]["fwe_sample_memory_bytes"] == 1 * 3000 * 48

    def test_lake_enabled_string_raises_type_error(self, profile_data):
        """lake_enabled='false' is truthy; passing a string must raise TypeError.

        T8.2 reads the switch from a Lambda environment variable (a string).
        Without this guard, lake_enabled='false' silently skips the
        MULTI_SAMPLE_NEEDS_LAKE gate.
        """
        with pytest.raises(TypeError, match="bool"):
            estimate(
                [{"signal_groups": [{"count": 1, "buffer_size": 2}], "upload_interval_s": 30}],
                profile_data,
                driving_hours_per_day=1.0,
                lake_enabled="false",  # type: ignore[arg-type]
            )

    def test_lake_enabled_true_bool_is_accepted(self, profile_data):
        """lake_enabled=True (bool) must not raise."""
        result = estimate(
            [{"signal_groups": [{"count": 1, "buffer_size": 1}], "upload_interval_s": 30}],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        assert "refusals" in result


# ---------------------------------------------------------------------------
# Warning 3 (cycle 2): aggregate outputs pinned + no-bytes-rate-warning test
# ---------------------------------------------------------------------------
#
# Two campaigns: continuous at 20 s + routine at 30 s, last-mile fleet type
# (72.86 h/month = 2.42867 h/day).
#
# Continuous at 20 s:
#   bytes_per_upload = 6160×17+55 = 104,775;  billed = ceil(104775/5120) = 21
#   uploads_per_hour = 180;  uploads_per_day = 2.42867 × 180 = 437.16
#   messages_per_day = 437.16 × 21 = 9180.36
#   bytes_per_day = 437.16 × 104,775 = 45,803,439
#
# Routine at 30 s (25 signals × 1 buffer = 25×17+55=480 bytes):
#   billed = 1;  uploads_per_hour = 120;  uploads_per_day = 291.44
#   messages_per_day = 291.44 × 1 = 291.44
#   bytes_per_day = 291.44 × 480 = 139,891
#
# Aggregate (h cancels in MB/h):
#   uploads_per_day  = 728.60
#   messages_per_day = 9471.80
#   bytes_per_day    ≈ 45,943,330
#   MB/h  = (180×104775 + 120×480)/1e6 = 18,917,100/1e6 = 18.9171
#   MB/month = 72.86 × 18.9171 ≈ 1378.3
#
# Survived mutations (cycle 2 review):
#   14. aggregate_messages += uploads  → 728.6, not 9471.8  → caught
#   15. bytes_per_day doubled          → MB/h ≈ 37.83       → caught
#   16. 31-day month                   → 1424.0, not 1378.3 → caught
#   17. MB/h in MiB                    → 18.04, not 18.92   → caught


class TestAggregateOutputs:
    def test_aggregate_two_campaigns_pinned_values(self, profile_data):
        """Continuous at 20 s plus routine at 30 s on the last-mile row pins all four
        aggregate figures from spec D7, catching all four survived cycle-2 mutations."""
        last_mile_hpm = profile_data["driving_hours_per_month"]["demo-lastmile-delivery"]
        hpd = last_mile_hpm / 30.0  # 72.86/30 ≈ 2.42867

        routine_campaign = {
            "signal_groups": [{"count": 25, "buffer_size": 1}],
            "upload_interval_s": 30,
        }
        result = estimate(
            [_campaign_continuous(20), routine_campaign],
            profile_data,
            driving_hours_per_day=hpd,
            lake_enabled=True,
        )
        agg = result["aggregate"]

        # uploads_per_day = hpd × (180 + 120) = hpd × 300
        expected_upd = hpd * 300
        assert abs(agg["uploads_per_day"] - expected_upd) < 0.01, (
            f"Expected uploads_per_day ≈ {expected_upd:.2f}, got {agg['uploads_per_day']:.2f}"
        )

        # messages_per_day = hpd × (180×21 + 120×1) = hpd × 3900
        expected_mpd = hpd * (180 * 21 + 120 * 1)
        assert abs(agg["messages_per_day"] - expected_mpd) < 0.01, (
            f"Expected messages_per_day ≈ {expected_mpd:.2f}, got {agg['messages_per_day']:.2f}. "
            "Mutation 14 (messages += uploads instead of messages_per_day) gives "
            f"≈ {expected_upd:.2f}."
        )

        # MB/h = (180×104775 + 120×480) / 1e6 (h cancels)
        expected_mph = (180 * 104_775 + 120 * 480) / 1_000_000
        assert abs(agg["mb_per_driving_hour"] - expected_mph) < 0.001, (
            f"Expected MB/h ≈ {expected_mph:.4f}, got {agg['mb_per_driving_hour']:.4f}. "
            f"Mutation 15 (bytes doubled) gives ≈ {expected_mph * 2:.4f}; "
            f"Mutation 17 (MiB) gives ≈ {(180*104_775+120*480)/1_048_576:.4f}."
        )

        # MB/month = last_mile_hpm × MB/h
        expected_mpm = last_mile_hpm * expected_mph
        assert abs(agg["mb_per_month"] - expected_mpm) < 0.1, (
            f"Expected MB/month ≈ {expected_mpm:.1f}, got {agg['mb_per_month']:.1f}. "
            f"Mutation 16 (31 days) gives ≈ {expected_mpm * 31 / 30:.1f}."
        )

    def test_no_bytes_rate_warning_just_under_limit(self, profile_data):
        """A single campaign whose bytes/s is just under 524,288 must NOT trigger
        BYTES_RATE_OVER_LIMIT.

        count=100, buffer_size=308, interval=1 s:
          bytes_per_upload = 100×308×17+55 = 523,655
          bytes_per_s      = 523,655 / 1   = 523,655 < 524,288

        Verifying that BYTES_RATE_OVER_LIMIT fires for just over (using the existing
        test_bytes_rate_warning which uses 601,910 B/s) confirms the boundary.
        """
        camp = {
            "signal_groups": [{"count": 100, "buffer_size": 308}],
            "upload_interval_s": 1,
        }
        result = estimate(
            [camp],
            profile_data,
            driving_hours_per_day=1.0,
            lake_enabled=True,
        )
        warning_codes = [w["code"] for w in result["warnings"]]
        assert "BYTES_RATE_OVER_LIMIT" not in warning_codes, (
            "523,655 B/s < 524,288 B/s: must NOT trigger BYTES_RATE_OVER_LIMIT"
        )


# ---------------------------------------------------------------------------
# Input validation additions (cycle 2 suggestions)
# ---------------------------------------------------------------------------


class TestInputValidationCycle2:
    def test_zero_buffer_raises(self, profile_data):
        """buffer_size=0 must raise ValueError.

        Mutation 18: `buf < 0` instead of `buf <= 0` accepts 0 silently,
        giving zero bytes and zero memory.
        """
        with pytest.raises(ValueError, match="buffer_size"):
            estimate(
                [{"signal_groups": [{"count": 1, "buffer_size": 0}], "upload_interval_s": 30}],
                profile_data,
                driving_hours_per_day=1.0,
                lake_enabled=True,
            )

    def test_unknown_fleet_type_raises_value_error(self, profile_data):
        """An unknown fleet_type must raise ValueError and name the known keys."""
        with pytest.raises(ValueError, match="fleet_type") as exc_info:
            estimate(
                [{"signal_groups": [{"count": 1, "buffer_size": 1}], "upload_interval_s": 30}],
                profile_data,
                fleet_type="nonexistent-fleet",
                lake_enabled=True,
            )
        # The error should name at least one known key
        known_keys = list(profile_data["driving_hours_per_month"].keys())
        assert any(k in str(exc_info.value) for k in known_keys), (
            f"ValueError message should name known keys {known_keys}, "
            f"got: {exc_info.value}"
        )

    def test_negative_driving_hours_raises(self, profile_data):
        """Negative driving_hours_per_day must raise ValueError.

        Without this guard, negative hours give a negative MB/month figure
        and skip rate checks.
        """
        with pytest.raises(ValueError, match="driving_hours_per_day"):
            estimate(
                [{"signal_groups": [{"count": 1, "buffer_size": 1}], "upload_interval_s": 30}],
                profile_data,
                driving_hours_per_day=-1.0,
                lake_enabled=True,
            )

    def test_zero_driving_hours_raises(self, profile_data):
        """driving_hours_per_day=0 must raise ValueError (causes division by zero)."""
        with pytest.raises(ValueError, match="driving_hours_per_day"):
            estimate(
                [{"signal_groups": [{"count": 1, "buffer_size": 1}], "upload_interval_s": 30}],
                profile_data,
                driving_hours_per_day=0.0,
                lake_enabled=True,
            )


def test_part_wire_bytes_zigzag_bands():
    """relative_time_ms is sint64 (zigzag): 2-byte up to 8,192 ms, 3-byte up to 1,048,576 ms."""
    from fwe_collection_estimate import _part_wire_bytes
    assert _part_wire_bytes(8) == 17
    assert _part_wire_bytes(9) == 18
    assert _part_wire_bytes(30) == 18
    assert _part_wire_bytes(1048) == 18
    assert _part_wire_bytes(1049) == 19
    assert _part_wire_bytes(None) == 19  # event upload sends the whole buffer (ages up to ~37 h)


def test_event_campaign_whole_buffer_refused():
    """Review cycle 3 W1: an event upload sends the whole unconsumed buffer (FWE
    CollectionInspectionEngine.cpp:782-797); 10 signals x 2,900 at 1 s span 48 min, so samples
    cost 19 B and every quarter exceeds 128 KiB."""
    data = load_profile_data()
    result = estimate(
        [{"signal_groups": [{"count": 10, "buffer_size": 2900}], "upload_interval_s": None}],
        data,
        lake_enabled=True,
    )
    codes = [r["code"] if isinstance(r, dict) else getattr(r, "code", r) for r in result["refusals"]]
    assert "SINGLE_PART_OVER_IOT_PAYLOAD" in codes


# ---------------------------------------------------------------------------
# Fix C: float upload_interval_s — _part_wire_bytes must accept float.
#
# campaign_options.estimator_groups returns upload_interval_s as float
# (float(periodMs) / 1000.0).  Before fix C, _normalize_estimator_groups
# truncated 1.5 → 1 (wrong upload rate).  After fix C, int(round(1.5*1000))
# = 1500 ms, giving uploads_per_day = 86400/1.5 when driving_hours_per_day=24.
#
# Mutant MUTANT-FIX-C: restore int() truncation in _part_wire_bytes →
#     test_float_upload_interval_correct_rate fails because uploads_per_day
#     would equal 86400/1.0 = 86400 instead of 86400/1.5 = 57600.
# ---------------------------------------------------------------------------

def test_float_upload_interval_runs_and_correct_rate():
    """estimate with upload_interval_s=1.5 runs without TypeError and
    produces uploads_per_day = 86400/1.5 (driving 24 h/day)."""
    data = load_profile_data()
    result = estimate(
        [{'signal_groups': [{'count': 1, 'buffer_size': 1}], 'upload_interval_s': 1.5}],
        data,
        driving_hours_per_day=24.0,
        lake_enabled=True,
    )
    # No errors expected for a tiny campaign.
    assert result['refusals'] == [], result['refusals']
    uploads_per_day = result['per_campaign'][0]['uploads_per_day']
    assert abs(uploads_per_day - 86400 / 1.5) < 0.001, uploads_per_day


# ---------------------------------------------------------------------------
# T9.1 — forward_records_per_s, FORWARD_BURST, event-campaign rate (spec D6)
# ---------------------------------------------------------------------------

def test_forward_burst_is_warning_not_refusal():
    """M3: FORWARD_BURST must be a warning, never a refusal."""
    data = load_profile_data()
    result = estimate(
        [{
            "signal_groups": [{"count": 1, "buffer_size": 1}],
            "upload_interval_s": None,
            "worst_case_interval_s": 10.0,
            "stored_bytes": 50 * 1_048_576,  # 50 MB
        }],
        data,
        lake_enabled=True,
        forward_records_per_s=10.0,
    )
    warn_codes = [w["code"] for w in result["warnings"]]
    ref_codes = [r["code"] for r in result["refusals"]]
    assert "FORWARD_BURST" in warn_codes, f"FORWARD_BURST must appear in warnings; got {warn_codes}"
    assert "FORWARD_BURST" not in ref_codes, (
        f"FORWARD_BURST must NOT be a refusal (M3); got refusals={ref_codes}"
    )


def test_forward_burst_absent_without_forward_records_per_s():
    """FORWARD_BURST is not emitted when forward_records_per_s is None."""
    data = load_profile_data()
    result = estimate(
        [{
            "signal_groups": [{"count": 1, "buffer_size": 1}],
            "upload_interval_s": None,
            "worst_case_interval_s": 10.0,
            "stored_bytes": 50 * 1_048_576,
        }],
        data,
        lake_enabled=True,
    )
    codes = [w["code"] for w in result["warnings"]]
    assert "FORWARD_BURST" not in codes


def test_event_campaign_worst_case_triggers_publish_rate_warning():
    """M1: worst_case_interval_s contributes to PUBLISH_RATE_OVER_LIMIT when forward_records_per_s > 0.

    Single event campaign at 0.005 s interval → 200 uploads/s > 100/s limit.
    Without the contribution (M1 mutant), aggregate_uploads_per_day=0, no warning fires.
    """
    data = load_profile_data()
    result = estimate(
        [{
            "signal_groups": [{"count": 1, "buffer_size": 1}],
            "upload_interval_s": None,
            "worst_case_interval_s": 0.005,  # 200/s — over the 100/s limit
            "stored_bytes": 0,
        }],
        data,
        lake_enabled=True,
        forward_records_per_s=10.0,
    )
    warn_codes = [w["code"] for w in result["warnings"]]
    assert "PUBLISH_RATE_OVER_LIMIT" in warn_codes, (
        f"expected PUBLISH_RATE_OVER_LIMIT from event-campaign rate; got {warn_codes}"
    )


def test_event_campaign_rate_not_in_per_campaign_or_aggregate():
    """per_campaign and aggregate are unchanged by forward_records_per_s (event campaigns)."""
    data = load_profile_data()
    result = estimate(
        [{
            "signal_groups": [{"count": 1, "buffer_size": 1}],
            "upload_interval_s": None,
            "worst_case_interval_s": 0.005,
            "stored_bytes": 0,
        }],
        data,
        lake_enabled=True,
        forward_records_per_s=10.0,
    )
    pc = result["per_campaign"][0]
    # Event-triggered: no per_campaign rate stats
    assert pc["uploads_per_day"] is None
    assert pc["bytes_per_day"] is None
    # Aggregate unchanged: only time-based campaigns contribute
    assert result["aggregate"]["uploads_per_day"] == 0.0


def test_event_campaign_worst_case_counts_without_forward_rate():
    """Spec D6: an event campaign's worst-case interval counts in the rate warnings whether or not store and forward
    is configured (architect fix: the coder's first version only counted it when a forward rate was passed)."""
    profile = load_profile_data()
    campaign = {
        "signal_groups": [{"count": 1, "buffer_size": 1, "signal_key": "66:0"}],
        "upload_interval_s": None,
        "worst_case_interval_s": 0.005,  # 200/s, over the 100/s limit
        "stored_bytes": 0,
    }
    result = estimate([campaign], profile, lake_enabled=True)
    assert "PUBLISH_RATE_OVER_LIMIT" in [w["code"] for w in result["warnings"]]
    assert "FORWARD_BURST" not in [w["code"] for w in result["warnings"]]
    assert result["refusals"] == []


def test_time_based_campaign_ignores_worst_case_interval():
    """A TIME_BASED campaign is rated by its upload interval only; a worst_case_interval_s on it is not added."""
    profile = load_profile_data()
    campaign = {
        "signal_groups": [{"count": 1, "buffer_size": 1, "signal_key": "66:0"}],
        "upload_interval_s": 10.0,
        "worst_case_interval_s": 0.005,
        "stored_bytes": 0,
    }
    result = estimate([campaign], profile, lake_enabled=True)
    assert "PUBLISH_RATE_OVER_LIMIT" not in [w["code"] for w in result["warnings"]]


# ---------------------------------------------------------------------------
# F9A.1 — MUST 1, 2, 4 (review g9 cycle 1 W3 survivors)
# ---------------------------------------------------------------------------

class TestF9A1EstimateSurvivors:
    """Catch the six surviving mutants from review g9 cycle 1 Warning 3.

    Mutation log:
    F9A.1-M1: `if sb > 0` → `if sb >= 0` (fwe_collection_estimate.py FORWARD_BURST guard).
       Caught by: test_forward_burst_absent_stored_bytes_zero_with_rate.
    F9A.1-M2: event bytes contribution dropped (event_bytes_per_s not incremented).
       Caught by: test_event_bytes_rate_over_limit_not_publish_rate.
    F9A.1-M3: `× wci` instead of `/ wci` for event_bytes_per_s.
       Caught by: test_event_bytes_rate_over_limit_not_publish_rate.
    F9A.1-M4: bytes check skipped when only event campaigns contribute.
       Caught by: test_event_bytes_rate_over_limit_not_publish_rate.
    F9A.1-M5: drain formula ignoring bytes per record (sb / forward_records_per_s, no bpu).
       Caught by: test_forward_burst_drain_seconds_in_reason.
    """

    def test_forward_burst_absent_stored_bytes_zero_with_rate(self):
        """MUST 1: FORWARD_BURST must NOT fire when stored_bytes=0, even with a forward rate.

        Named mutant F9A.1-M1: `if sb > 0` → `if sb >= 0` → FORWARD_BURST fires for every
        campaign regardless of stored_bytes.  This test has stored_bytes=0 and a forward rate,
        so the mutant produces FORWARD_BURST while the correct code does not.
        """
        data = load_profile_data()
        result = estimate(
            [{
                "signal_groups": [{"count": 1, "buffer_size": 1}],
                "upload_interval_s": None,
                "worst_case_interval_s": 10.0,
                "stored_bytes": 0,                # zero stored → no burst warning
            }],
            data,
            lake_enabled=True,
            forward_records_per_s=10.0,            # rate is present
        )
        warn_codes = [w["code"] for w in result["warnings"]]
        assert "FORWARD_BURST" not in warn_codes, (
            f"FORWARD_BURST must be absent when stored_bytes=0 (mutant F9A.1-M1 fires here); "
            f"got {warn_codes}"
        )

    def test_event_bytes_rate_over_limit_not_publish_rate(self):
        """MUST 2: event campaign with sub-second worst case trips BYTES_RATE_OVER_LIMIT
        but NOT PUBLISH_RATE_OVER_LIMIT.

        Named mutants caught:
          F9A.1-M2 (event bytes dropped): event_bytes_per_s stays 0, no BYTES_RATE.
          F9A.1-M3 (mul wci instead of div wci):
            correct: 300003/0.5=600006 > 524288 -> BYTES_RATE fires.
            mutant:  300003*0.5=150001 < 524288 -> BYTES_RATE absent, test fails.
          F9A.1-M4 (bytes check skipped for events): the BYTES_RATE block is never reached.

        Setup: 1 event campaign, worst_case_interval_s=0.5 -> 2 uploads/s (< 100/s, no PUBLISH_RATE).
        buffer_size=17644, bpsw=17 -> bytes_per_upload=55+17644*17=300003.
        300003/0.5=600006 > 524288 -> BYTES_RATE fires.
        """
        data = load_profile_data()
        result = estimate(
            [{
                "signal_groups": [{"count": 1, "buffer_size": 17644}],
                "upload_interval_s": None,
                "worst_case_interval_s": 0.5,      # 2 uploads/s -- well under 100/s limit
                "stored_bytes": 0,
            }],
            data,
            lake_enabled=True,
        )
        pc = result["per_campaign"][0]
        warn_codes = [w["code"] for w in result["warnings"]]
        assert pc["bytes_per_upload"] == 300_003, (
            f"expected bytes_per_upload=300003; got {pc['bytes_per_upload']}"
        )
        assert "BYTES_RATE_OVER_LIMIT" in warn_codes, (
            f"expected BYTES_RATE_OVER_LIMIT (mutants F9A.1-M2/M3/M4 each suppress it); "
            f"got {warn_codes}"
        )
        assert "PUBLISH_RATE_OVER_LIMIT" not in warn_codes, (
            f"2 uploads/s must not trigger PUBLISH_RATE (> 100/s needed); got {warn_codes}"
        )

    def test_forward_burst_drain_seconds_in_reason(self):
        """MUST 4: FORWARD_BURST reason includes the computed drain seconds.

        Named mutant F9A.1-M5: drain_s = sb / forward_records_per_s (omits bpu divisor) →
        drain = 10,485,760 / 10 = 1,048,576 s instead of 10,485,760 / (10 × 72) = 14,563.6 s.
        The test asserts the correct drain value in the reason text, so the mutant fails it.

        Known inputs:
          stored_bytes = 10 × 1,048,576 = 10,485,760
          forward_records_per_s = 10.0
          signal_groups: 1 signal, buffer=1 → total_samples=1,
            bytes_per_upload = 55 + 1 × 17 = 72
          drain_s = 10,485,760 / (10 × 72) = 14,563.6 (formatted to 1 dp)
        """
        data = load_profile_data()
        result = estimate(
            [{
                "signal_groups": [{"count": 1, "buffer_size": 1}],
                "upload_interval_s": None,
                "worst_case_interval_s": 10.0,
                "stored_bytes": 10 * 1_048_576,
            }],
            data,
            lake_enabled=True,
            forward_records_per_s=10.0,
        )
        burst_warnings = [w for w in result["warnings"] if w["code"] == "FORWARD_BURST"]
        assert burst_warnings, f"expected FORWARD_BURST warning; got warnings={result['warnings']}"
        reason = burst_warnings[0]["reason"]
        assert "14563.6" in reason, (
            f"drain seconds (14563.6) must appear in FORWARD_BURST reason "
            f"(mutant F9A.1-M5 would give 1048576.0 instead); got: {reason!r}"
        )


# ---------------------------------------------------------------------------
# MUST 2 — S&F campaigns are not live traffic (spec F24)
# ---------------------------------------------------------------------------

class TestSnfNotLiveTraffic:
    """MUST 2: S&F campaigns (stored_bytes > 0) are excluded from live-rate checks.

    Named mutants:
      M2 (time-based S&F counted live): a TIME_BASED S&F at collection rate alone
         over the publish limit would trigger PUBLISH_RATE_OVER_LIMIT — this test
         shows it must NOT when forward_rate is low.
      M3 (forward load added per campaign): two S&F campaigns would double-count
         the forwarding load, giving 2×forward_rate in the reason text.
      M4 (forward load dropped entirely): forward_rate × max_bpu above bytes limit
         gives no BYTES_RATE warning.
    """

    def test_snf_time_based_no_publish_rate_when_forward_rate_low(self):
        """M2 (time-based): S&F TIME_BASED alone over publish limit → no PUBLISH_RATE warning.

        driving=1 h/day, upload_interval_s=1 → 3600 uploads/h → 1 upload/s exactly (at limit).
        With 101 such campaigns the live rate would be 101/s > 100/s.  But all have
        stored_bytes > 0 so they are S&F — excluded from live rate.
        forward_records_per_s=0.001 → 0.001/s well under the 100/s limit.
        """
        data = load_profile_data()
        camp = {
            "signal_groups": [{"count": 1, "buffer_size": 1}],
            "upload_interval_s": 1,
            "stored_bytes": 1_000,
        }
        result = estimate(
            [camp] * 101, data,
            driving_hours_per_day=1.0, lake_enabled=True,
            forward_records_per_s=0.001,
        )
        warn_codes = [w["code"] for w in result["warnings"]]
        assert "PUBLISH_RATE_OVER_LIMIT" not in warn_codes, (
            f"S&F campaigns must not contribute to live publish rate; got {warn_codes}"
        )

    def test_snf_event_campaign_not_counted_live(self):
        """M2b: an S&F event campaign firing at most every 0.005 s (200/s worst case, over the 100/s limit)
        sends nothing live, so with a low forward rate there is no PUBLISH_RATE warning; the same campaign
        without stored bytes gets it (control)."""
        data = load_profile_data()

        def camp(stored):
            return {"signal_groups": [{"count": 1, "buffer_size": 1}], "upload_interval_s": None,
                    "worst_case_interval_s": 0.005, "stored_bytes": stored}

        snf = estimate([camp(1_000)], data, driving_hours_per_day=1.0, lake_enabled=True,
                       forward_records_per_s=0.001)
        assert "PUBLISH_RATE_OVER_LIMIT" not in [w["code"] for w in snf["warnings"]], snf["warnings"]
        live = estimate([camp(0)], data, driving_hours_per_day=1.0, lake_enabled=True,
                        forward_records_per_s=0.001)
        assert "PUBLISH_RATE_OVER_LIMIT" in [w["code"] for w in live["warnings"]], live["warnings"]

    def test_non_snf_time_based_still_triggers_publish_rate(self):
        """M2 control: same setup but stored_bytes=0 → live and PUBLISH_RATE fires."""
        data = load_profile_data()
        camp = {
            "signal_groups": [{"count": 1, "buffer_size": 1}],
            "upload_interval_s": 1,
            "stored_bytes": 0,
        }
        result = estimate(
            [camp] * 101, data,
            driving_hours_per_day=1.0, lake_enabled=True,
        )
        warn_codes = [w["code"] for w in result["warnings"]]
        assert "PUBLISH_RATE_OVER_LIMIT" in warn_codes, (
            f"Non-S&F campaign at 101/s must trigger PUBLISH_RATE_OVER_LIMIT; got {warn_codes}"
        )

    def test_forward_rate_x_bpu_above_bytes_limit_gives_bytes_rate(self):
        """M4: when forward_rate × max_bpu > bytes limit → BYTES_RATE_OVER_LIMIT.

        forward_records_per_s=10, bytes_per_upload=55+1×17=72 (1 signal, buf=1).
        Needs bytes/s > 524288.  Use 1 signal buf=73041:
          bytes_per_upload = 55 + 73041×17 = 1,241,752
          forward_rate × bpu = 10 × 1,241,752 = 12,417,520 > 524,288 → BYTES_RATE.
        """
        data = load_profile_data()
        camp = {
            "signal_groups": [{"count": 1, "buffer_size": 73041}],
            "upload_interval_s": 60,
            "worst_case_interval_s": None,
            "stored_bytes": 50_000,
        }
        result = estimate([camp], data, lake_enabled=True, forward_records_per_s=10.0)
        warn_codes = [w["code"] for w in result["warnings"]]
        assert "BYTES_RATE_OVER_LIMIT" in warn_codes, (
            f"forward_rate × bpu > bytes limit must give BYTES_RATE_OVER_LIMIT; got {warn_codes}"
        )

    def test_forward_publishes_counted_once_not_per_snf_campaign(self):
        """Review p51 cycle 1 W2 (R3): the agent-wide forward limiter adds forward_records_per_s publishes/s
        once. Two S&F campaigns at 60 records/s stay under the 100/s limit (counted per campaign: 120/s);
        a single forward rate of 101/s is over it (control), with the exact rate in the reason."""
        data = load_profile_data()
        camp = {"signal_groups": [{"count": 1, "buffer_size": 1}], "upload_interval_s": 60, "stored_bytes": 1_000}
        two = estimate([camp, dict(camp)], data, lake_enabled=True, forward_records_per_s=60.0)
        assert "PUBLISH_RATE_OVER_LIMIT" not in [w["code"] for w in two["warnings"]], two["warnings"]
        over = estimate([camp], data, lake_enabled=True, forward_records_per_s=101.0)
        reason = next(w["reason"] for w in over["warnings"] if w["code"] == "PUBLISH_RATE_OVER_LIMIT")
        assert "Total publish rate 101.00/s" in reason, reason

    def test_two_snf_campaigns_forward_load_added_once(self):
        """M3: several S&F campaigns add the forwarding load once, at the largest upload.

        forward_records_per_s=10; campaigns [small, large, small].
        large: bytes_per_upload = 55 + 73041×17 = 1,241,752  (the max)
        small: bytes_per_upload = 55 + 1×17 = 72
        Once at the max = 10 × 1,241,752 = 12,417,520 B/s (the reason's exact number).
        Per campaign would give 37,252,560; the sum of uploads 12,418,960; the first or last
        campaign's upload 720 (no warning at all).
        """
        data = load_profile_data()
        camp_a = {
            "signal_groups": [{"count": 1, "buffer_size": 73041}],
            "upload_interval_s": 60,
            "stored_bytes": 50_000,
        }
        camp_b = {
            "signal_groups": [{"count": 1, "buffer_size": 1}],
            "upload_interval_s": 60,
            "stored_bytes": 50_000,
        }
        # Largest campaign in the middle (review p51 cycles 1-2): the load uses the MAX upload, not the
        # first, the last or the sum.
        result = estimate([camp_b, camp_a, dict(camp_b)], data, lake_enabled=True, forward_records_per_s=10.0)
        warn_codes = [w["code"] for w in result["warnings"]]
        assert "BYTES_RATE_OVER_LIMIT" in warn_codes, (
            f"one-time forwarding load must trigger BYTES_RATE; got {warn_codes}"
        )
        reason = next(w["reason"] for w in result["warnings"] if w["code"] == "BYTES_RATE_OVER_LIMIT")
        # 10 × 1,241,752 = 12,417,520 B/s (rounded to nearest int in the message)
        assert "12417520" in reason, (
            f"forward load must be added ONCE (12417520 B/s), not twice; got reason={reason!r}"
        )
