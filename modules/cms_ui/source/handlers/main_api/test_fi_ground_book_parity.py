"""Parity test: CMS pair_booking against the shared fixture (spec D1, D10b, task 11.6e).

The fixture file ``tests/data/fi_pairing_cases.json`` is byte-identical to
``agents/fi_sim_operator/tests/fixtures/pairing_cases.json`` in the AVX repo.
Both tests pin the same sha256.

CMS's ``pair_booking(grounding, candidates, actions, now_iso)`` takes an ``actions``
dict keyed by ``decision_id(finding_id)`` (contract § 4).  This test builds that dict
from each case's ``decided_finding_ids`` list using the same ``decision_id`` formula
as ``fi_action_queue`` — implemented inline to avoid importing the full module.

Run from modules/cms_ui/source/handlers/main_api/:
    ../../../../../.venv/bin/python -m pytest -p no:cacheprovider -q \\
        test_fi_ground_book_parity.py
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fi_ground_book as gb  # noqa: E402 — must be after sys.path.insert

# ── constants ──────────────────────────────────────────────────────────────────

FIXTURE_PATH = (
    pathlib.Path(__file__).parent / "tests" / "data" / "fi_pairing_cases.json"
)

# Same pin as in AVX test_pairing_parity_fixture.py
SHA256_PIN = "aca14b8dacb90b6ff805ba051dae3d4e5142a1573e5214441aa812ba8dd4a0d4"

# ── helpers ────────────────────────────────────────────────────────────────────


def _decision_id(finding_id: str) -> str:
    """Reproduce fi_action_queue.decision_id without importing the whole module.

    Contract § 4: sha256(f"{finding_id}|fi-decision")[:32] formatted as UUID-like.
    """
    h = hashlib.sha256(f"{finding_id}|fi-decision".encode()).hexdigest()[:32]
    return f"AVX-ACT-{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def _actions_from(decided_finding_ids: list[str]) -> dict:
    """Build the actions dict CMS pair_booking expects."""
    return {
        _decision_id(fid): {"action_id": _decision_id(fid), "finding_id": fid}
        for fid in decided_finding_ids
    }


def _load() -> dict:
    return json.loads(FIXTURE_PATH.read_bytes())


def _run_cms(case: dict, data: dict) -> tuple:
    return gb.pair_booking(
        case["grounding"],
        case["candidates"],
        _actions_from(case["decided_finding_ids"]),
        data["now_iso"],
    )


# ── sha256 pin ─────────────────────────────────────────────────────────────────


def test_fixture_sha256_equals_avx_pin() -> None:
    """CMS copy's sha256 must equal the AVX test's pinned literal (byte-identical)."""
    actual = hashlib.sha256(FIXTURE_PATH.read_bytes()).hexdigest()
    assert actual == SHA256_PIN, (
        f"fi_pairing_cases.json sha256 mismatch (got {actual}); "
        "ensure the file is a byte-identical copy of AVX's pairing_cases.json "
        "and update SHA256_PIN in both tests."
    )


# ── parametrised parity tests ─────────────────────────────────────────────────

_DATA = _load()
_CASES = _DATA["cases"]


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_cms_pairing_case(case: dict) -> None:
    """CMS pair_booking must return the expected outcome for every fixture case."""
    booking, reason = _run_cms(case, _DATA)

    # Cases with a known difference use cms_expected; all others use expected.
    exp = case.get("cms_expected") or case["expected"]
    exp_fid: str | None = exp["booking_finding_id"]
    exp_reason: str | None = exp["reason"]

    known_diff = case.get("known_difference")
    label = f"[{case['name']}]"
    if known_diff:
        label += f" [known_difference: {known_diff}]"

    assert reason == exp_reason, f"{label} reason: got {reason!r}, want {exp_reason!r}"
    if exp_fid is None:
        assert booking is None, f"{label} booking should be None, got {booking!r}"
    else:
        assert booking is not None, f"{label} booking should not be None"
        assert booking["finding_id"] == exp_fid, (
            f"{label} booking_finding_id: got {booking['finding_id']!r}, want {exp_fid!r}"
        )


# ── M2 mutant: CMS latest-wins order flipped ──────────────────────────────────


def test_m2_min_vs_max_fixture_sanity() -> None:
    """Note: the real M2 mutation (max→min in fi_ground_book.py:105) is caught by
    the parametrised cases latest_eligible_wins and tiebreak_by_finding_id above.
    This helper confirms the fixture has distinct computed_at values so those cases
    are meaningful; it does not mutate any production code.
    """
    data = _load()
    case = next(c for c in data["cases"] if c["name"] == "latest_eligible_wins")

    # Normal call: must return BOOK-10B (the newer candidate)
    booking_normal, reason_normal = _run_cms(case, data)
    assert reason_normal is None, (
        f"control failed: latest_eligible_wins must pair; got reason={reason_normal!r}"
    )
    assert booking_normal is not None
    assert booking_normal["finding_id"] == case["expected"]["booking_finding_id"], (
        "control failed: wrong booking returned"
    )

    # M2 mutant simulation: pick the OLDEST (min) candidate
    def _sort_key(c: dict) -> tuple:
        return (c.get("computed_at", ""), c.get("finding_id", ""))

    candidates = case["candidates"]
    mutant_best_id = min(candidates, key=_sort_key)["finding_id"]
    expected_id = case["expected"]["booking_finding_id"]

    assert mutant_best_id != expected_id, (
        "M2 not distinguishable: min and max return the same candidate — "
        "check that latest_eligible_wins has candidates with distinct computed_at"
    )
    assert mutant_best_id == "BOOK-10A", (
        f"M2 mutant should pick BOOK-10A (oldest); got {mutant_best_id!r}"
    )
