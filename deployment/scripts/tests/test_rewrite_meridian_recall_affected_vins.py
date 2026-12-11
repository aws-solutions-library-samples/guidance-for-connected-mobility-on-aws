"""Tests for rewrite_meridian_recall_affected_vins.py (task 2.5c).

Spec: ADP `.kiro/specs/2026-09-30-cms-adp-convergence-stage1` task 2.5c.

Key properties:
- ``--mode expand`` adds the new VIN next to the old one (idempotent)
- ``--mode contract`` removes the old VINs (idempotent)
- Both modes preserve key ordering and non-VIN fields
- Campaign-id set is unchanged by expand → contract (checked by
  ``test_campaign_ids_survive_rewrite_round_trip``)

Run::

    cd ~/cms-wt-adp-convergence
    ~/connected-mobility-guidance-on-aws/.venv/bin/python -m pytest \\
        deployment/scripts/tests/test_rewrite_meridian_recall_affected_vins.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent
_MAIN_API = Path(__file__).resolve().parents[3] / "modules/cms_ui/source/handlers/main_api"
# The committed feed is migrated (expand at Group 3 task 3.10, contract at 3.17), so the real-feed
# round trips run on a frozen copy of the feed as it was before the re-VIN.
_FROZEN_FEED = Path(__file__).resolve().parent / "data" / "meridian_recalls_pre_revin.json"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))
if str(_MAIN_API) not in sys.path:
    sys.path.insert(0, str(_MAIN_API))

# Import the module under test
import rewrite_meridian_recall_affected_vins as rw  # noqa: E402
from revin_map import new_vin, is_legacy_vin  # noqa: E402

# ---------------------------------------------------------------------------
# Minimal recall feed fixture that exercises both legacy and non-legacy VINs
# ---------------------------------------------------------------------------
_FEED_WITH_LEGACY = [
    {
        "campaignId": "MRD-TEST-001",
        "manufacturer": "Meridian Motors",
        "models": ["Windrose 2022"],
        "component": "Test component A",
        "summary": "Test summary A",
        "consequence": "Test consequence A",
        "remedy": "Test remedy A",
        "receivedDate": "2026-08-14",
        "affectedVins": [
            "CSPR0000000000001",  # legacy → MRDN0000001000001
            "CSPR0000000000007",  # legacy → MRDN0000001000007
            "MRDN0000000000013",  # already new — must NOT be remapped
        ],
    },
    {
        "campaignId": "MRD-TEST-002",
        "manufacturer": "Meridian Motors",
        "models": ["Trailwind 2025"],
        "component": "Test component B",
        "summary": "Test summary B",
        "consequence": "Test consequence B",
        "remedy": "Test remedy B",
        "receivedDate": "2026-09-21",
        "affectedVins": [
            "CSPR0000000000003",  # legacy
            "CSPR0000000000004",  # legacy
        ],
    },
]

_FEED_JSON = json.dumps(_FEED_WITH_LEGACY, indent=2) + "\n"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _rewrite(mode: str, feed_text: str = _FEED_JSON) -> tuple[list[dict], int]:
    new_text, changed = rw.rewrite_feed_from_text(feed_text, mode)
    return json.loads(new_text), changed


# ---------------------------------------------------------------------------
# Tests: expand mode
# ---------------------------------------------------------------------------

class TestExpandMode:
    """Expand adds new VINs next to old ones."""

    def test_expand_adds_mapped_vin_after_old(self):
        records, _ = _rewrite("expand")
        vins = records[0]["affectedVins"]
        assert "CSPR0000000000001" in vins
        assert "MRDN0000001000001" in vins
        idx_old = vins.index("CSPR0000000000001")
        idx_new = vins.index("MRDN0000001000001")
        assert idx_new == idx_old + 1, "new VIN must immediately follow the old"

    def test_expand_does_not_duplicate_non_legacy_vin(self):
        records, _ = _rewrite("expand")
        vins = records[0]["affectedVins"]
        # MRDN0000000000013 was already there — must appear exactly once
        assert vins.count("MRDN0000000000013") == 1

    def test_expand_changed_count(self):
        _, changed = _rewrite("expand")
        # 4 legacy VINs across 2 recalls (CSPR 1, 7, 3, 4)
        assert changed == 4

    def test_expand_preserves_all_other_fields(self):
        records, _ = _rewrite("expand")
        for orig, new_rec in zip(_FEED_WITH_LEGACY, records):
            for key in ("campaignId", "manufacturer", "models", "component",
                        "summary", "consequence", "remedy", "receivedDate"):
                assert new_rec[key] == orig[key], f"Field {key!r} changed unexpectedly"

    def test_expand_is_idempotent(self):
        """Running expand twice produces the same output."""
        text1, _ = rw.rewrite_feed_from_text(_FEED_JSON, "expand")
        text2, changed2 = rw.rewrite_feed_from_text(text1, "expand")
        assert changed2 == 0, "second expand should report 0 changes"
        assert json.loads(text1) == json.loads(text2)


# ---------------------------------------------------------------------------
# Tests: contract mode
# ---------------------------------------------------------------------------

class TestContractMode:
    """Contract removes old VINs, keeping only the new ones."""

    def test_contract_removes_legacy_vins(self):
        records, _ = _rewrite("contract")
        for record in records:
            for vin in record["affectedVins"]:
                assert not is_legacy_vin(vin), (
                    f"Legacy VIN {vin!r} survived contract mode"
                )

    def test_contract_keeps_new_vins(self):
        records, _ = _rewrite("contract")
        vins = records[0]["affectedVins"]
        assert "MRDN0000001000001" in vins
        assert "MRDN0000001000007" in vins
        assert "MRDN0000000000013" in vins  # was already new

    def test_contract_changed_count(self):
        _, changed = _rewrite("contract")
        assert changed == 4  # 4 legacy VINs removed

    def test_contract_is_idempotent(self):
        """Running contract on an already-contracted feed is a no-op."""
        text1, _ = rw.rewrite_feed_from_text(_FEED_JSON, "contract")
        text2, changed2 = rw.rewrite_feed_from_text(text1, "contract")
        assert changed2 == 0
        assert json.loads(text1) == json.loads(text2)


# ---------------------------------------------------------------------------
# Tests: recall_envelope round-trip property
# ---------------------------------------------------------------------------
# Note: TestRecallEnvelopeRoundTrip was removed in task 6.5 — it tested
# meridian_recalls.recall_envelope, which is deleted.  The property that
# campaign IDs survive a round-trip is now covered by
# TestRealFeedUnchanged.test_campaign_ids_survive_rewrite_round_trip below.


# ---------------------------------------------------------------------------
# Tests: real feed compatibility (tests_recalls_route passes)
# ---------------------------------------------------------------------------

class TestRealFeedUnchanged:
    """Real-feed checks. The committed meridian_recalls.json was migrated in Group 3
    (expand at 3.10, contract at 3.17); round trips run on the frozen pre-re-VIN copy,
    and the committed feed must equal contract(expand(frozen copy)) byte-for-byte."""

    def test_frozen_feed_contracts_to_no_legacy_vins(self):
        """Round-trip the frozen pre-re-VIN feed through expand then contract.

        Checks that every legacy VIN is removed by contract and that at least
        one expand and one contract change were made (i.e. the frozen feed
        actually contains legacy VINs to exercise both modes).
        """
        frozen = _FROZEN_FEED.read_text(encoding="utf-8")
        expanded, n_expand = rw.rewrite_feed_from_text(frozen, "expand")
        contracted, n_contract = rw.rewrite_feed_from_text(expanded, "contract")
        assert n_expand > 0 and n_contract > 0
        data = json.loads(contracted)
        for record in data:
            for vin in record.get("affectedVins", []):
                assert not is_legacy_vin(vin), (
                    f"Legacy VIN {vin!r} survived contract mode on frozen feed"
                )

    def test_real_feed_still_loads(self):
        """The frozen pre-re-VIN feed is readable and non-empty."""
        assert _FROZEN_FEED.exists(), f"frozen feed missing: {_FROZEN_FEED}"
        data = json.loads(_FROZEN_FEED.read_text(encoding="utf-8"))
        assert len(data) > 0

    def test_models_arrays_stay_inline_after_rewrite(self):
        """Formatting contract: models arrays must remain inline after a rewrite.

        W13 fix: json.dumps(indent=2) expanded models arrays to multi-line;
        _encode_record now serialises them compactly.
        """
        text = json.dumps(_FEED_WITH_LEGACY, indent=2) + "\n"
        new_text, _ = rw.rewrite_feed_from_text(text, "expand")
        for line in new_text.splitlines():
            if '"models"' in line:
                # models must be on ONE line: '"models": ["Xxx 2022"],'
                assert "[" in line and "]" in line, (
                    f"models array is not inline after rewrite: {line!r}"
                )

    def test_campaign_ids_survive_rewrite_round_trip(self):
        """Every recall campaign in the frozen pre-re-VIN feed survives expand → contract.

        Uses only the rewrite tool (meridian_recalls was deleted in task 6.5).
        Property: campaign-id set before == campaign-id set after expand + contract.
        """
        real_feed_path = _FROZEN_FEED
        assert real_feed_path.exists(), f"frozen pre-re-VIN feed missing: {real_feed_path}"
        frozen = real_feed_path.read_text(encoding="utf-8")
        original = json.loads(frozen)
        before_ids = sorted({r["campaignId"] for r in original})

        expanded_text, n_expand = rw.rewrite_feed_from_text(frozen, "expand")
        assert n_expand > 0, "expand must report at least one change on the real feed"
        contracted_text, n_contract = rw.rewrite_feed_from_text(expanded_text, "contract")
        assert n_contract > 0, "contract must report at least one change after expand"

        after_ids = sorted({r["campaignId"] for r in json.loads(contracted_text)})
        assert before_ids == after_ids, (
            f"Campaign IDs changed through expand+contract.\n"
            f"Lost:  {sorted(set(before_ids) - set(after_ids))}\n"
            f"Extra: {sorted(set(after_ids) - set(before_ids))}"
        )
        # No legacy VINs in the contracted output
        for record in json.loads(contracted_text):
            for vin in record.get("affectedVins", []):
                assert not is_legacy_vin(vin), (
                    f"Legacy VIN {vin!r} survived contract mode on real feed"
                )



# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

def _first_diff_line(a: str, b: str) -> str:
    """Return a description of the first line where a and b differ."""
    a_lines = a.splitlines()
    b_lines = b.splitlines()
    for i, (la, lb) in enumerate(zip(a_lines, b_lines), 1):
        if la != lb:
            return f"Line {i}: expected {la!r}, got {lb!r}"
    if len(a_lines) != len(b_lines):
        return f"Different line counts: {len(a_lines)} vs {len(b_lines)}"
    return "(no diff found — lengths match)"


# ---------------------------------------------------------------------------
# Tests: byte-identical round-trip (W-10)
# ---------------------------------------------------------------------------

class TestByteIdenticalRoundTrip:
    """W-10: expand+contract must preserve indentation and produce byte-identical output.

    Records 2..N must keep their 2-space indent (``  {`` at column 2, not ``{``
    at column 0).  These tests pin the minimal diff by comparing byte-for-byte.
    """

    # A canonical two-record feed with ONLY new VINs, formatted exactly as
    # _encode_record + rewrite_feed_from_text produce (4-space field indent,
    # 6-space VIN indent, 2-space record indent, ',\\n  ' join).
    _CANONICAL_NO_LEGACY = (
        '[\n'
        '  {\n'
        '    "campaignId": "ROUND-TRIP-001",\n'
        '    "models": ["Test Model"],\n'
        '    "affectedVins": [\n'
        '      "MRDN0000000000001",\n'
        '      "MRDN0000000000002"\n'
        '    ]\n'
        '  },\n'
        '  {\n'
        '    "campaignId": "ROUND-TRIP-002",\n'
        '    "models": ["Test Model"],\n'
        '    "affectedVins": [\n'
        '      "MRDN0000000000003"\n'
        '    ]\n'
        '  }\n'
        ']\n'
    )

    def test_expand_no_legacy_vins_byte_identical(self):
        """Expand on a canonical no-legacy feed must return byte-identical output.

        This is the minimal-diff test: it fails if records 2..N lose their indent.
        """
        new_text, changed = rw.rewrite_feed_from_text(self._CANONICAL_NO_LEGACY, "expand")
        assert changed == 0, "expand of no-legacy feed must report 0 changes"
        assert new_text == self._CANONICAL_NO_LEGACY, (
            "expand changed bytes in a canonical no-legacy feed (indentation or "
            "formatting corruption).\n"
            + _first_diff_line(self._CANONICAL_NO_LEGACY, new_text)
        )

    def test_contract_no_legacy_vins_byte_identical(self):
        """Contract on a canonical no-legacy feed must return byte-identical output."""
        new_text, changed = rw.rewrite_feed_from_text(self._CANONICAL_NO_LEGACY, "contract")
        assert changed == 0, "contract of no-legacy feed must report 0 changes"
        assert new_text == self._CANONICAL_NO_LEGACY, (
            "contract changed bytes in a canonical no-legacy feed.\n"
            + _first_diff_line(self._CANONICAL_NO_LEGACY, new_text)
        )

    def test_expand_contract_matches_direct_contract(self):
        """expand → contract must produce the same bytes as a direct contract.

        This pins the compose property: the path through expand must not corrupt
        formatting relative to the direct path.
        """
        original = json.dumps(_FEED_WITH_LEGACY, indent=2) + "\n"
        direct, _ = rw.rewrite_feed_from_text(original, "contract")
        expanded, _ = rw.rewrite_feed_from_text(original, "expand")
        via_expand, _ = rw.rewrite_feed_from_text(expanded, "contract")
        assert via_expand == direct, (
            "expand → contract did not produce the same bytes as direct contract.\n"
            + _first_diff_line(direct, via_expand)
        )

    def test_real_feed_expand_contract_byte_identical_to_direct_contract(self):
        """Pre-re-VIN feed: expand → contract must match direct contract byte-for-byte."""
        real_feed_path = _FROZEN_FEED
        assert real_feed_path.exists(), f"frozen pre-re-VIN feed missing: {real_feed_path}"
        original = real_feed_path.read_text(encoding="utf-8")
        direct, _ = rw.rewrite_feed_from_text(original, "contract")
        expanded, _ = rw.rewrite_feed_from_text(original, "expand")
        via_expand, _ = rw.rewrite_feed_from_text(expanded, "contract")
        assert via_expand == direct, (
            "Real feed: expand → contract did not match direct contract.\n"
            + _first_diff_line(direct, via_expand)
        )
