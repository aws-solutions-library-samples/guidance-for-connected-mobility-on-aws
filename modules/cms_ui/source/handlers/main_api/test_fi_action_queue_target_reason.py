"""The target's own refusal sentence on the FI Action Queue (AVX contract § 10b, v2.8).

AVX records the sentence CMS (or DMS, for a warranty 422) sent with a refusal in the audit
entry's ``target_reason``, beside the fixed § 10a ``failure_reason``. A refused item shows
it instead of "CMS refused the request (HTTP 409)."; everything else falls back to today's
sentence. CMS re-checks the stored text with AVX's cleaning rules, because the table is
the only boundary between AVX's writer and this screen.

AVX issue: ``issues/2026-10-23-executor-drops-cms-refusal-reason/``.

Run from ``modules/cms_ui/source/handlers/main_api/``::

    python3 -m pytest test_fi_action_queue_target_reason.py -q
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from decimal import Decimal
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fi_action_queue as q  # noqa: E402

NOW = datetime(2026, 10, 23, 15, 0, 0, tzinfo=timezone.utc)
GROUNDED = "Vehicle MRDVEH00000000021 is grounded and can't be moved."
TODAY = "CMS refused the request (HTTP 409)."


def _finding():
    return {
        "finding_id": "FIND-A1", "fleet_id": "FLEET-A", "agent_id": "agent-fi-rebalancing",
        "finding_kind": "fleet.rebalance.move", "headline": "Move 1 car",
        "computed_at": "2026-10-23T14:00:00Z", "expires_at": "2026-10-24T14:00:00Z",
        "scope": {"fleet_id": "FLEET-A"},
        "recommended_action": {"action_kind": "move_vehicles", "target_system": "cms",
                               "parameters": {}},
    }


def _refused_entry(**over):
    e = {"at": "2026-10-23T14:56:00Z", "by": "executor-cms",
         "from_status": "pending_execution", "to_status": "declined",
         "failure_kind": "target_refused", "retry_count": Decimal("0"),
         "error_status": Decimal("409"), "failure_reason": TODAY, "target_reason": GROUNDED}
    e.update(over)
    return {k: v for k, v in e.items() if v is not None}


def _action(entry, status="declined", target="cms", kind="move_vehicles"):
    return {"action_id": q.decision_id("FIND-A1"), "finding_id": "FIND-A1", "fleet_id": "FLEET-A",
            "action_kind": kind, "target_system": target, "status": status,
            "decision": "approved", "decided_by": {"kind": "operator", "id": "sub-a"},
            "created_at": "2026-10-23T14:50:00Z", "updated_at": "2026-10-23T14:56:00Z",
            "parameters": {}, "audit_trail": [entry]}


def _status(entry, status="declined", target="cms", kind="move_vehicles"):
    return q.queue_status(_finding(), _action(entry, status, target, kind), NOW)


# ── Shown ───────────────────────────────────────────────────────────────────

def test_a_refused_item_shows_the_targets_own_sentence():
    assert _status(_refused_entry()) == ("refused", GROUNDED, 409)


def test_the_queue_item_and_its_audit_trail_carry_it():
    item = q.queue_item(_finding(), _action(_refused_entry()), NOW, caller_sub="sub-a")
    assert item["statusReason"] == GROUNDED
    trail = item["decision"]["auditTrail"]
    assert trail[0]["targetReason"] == GROUNDED
    assert trail[0]["failureReason"] == TODAY  # the § 10a sentence is still returned


def test_an_oversized_stored_value_is_refused_before_cleaning():
    entry = _refused_entry(target_reason="x" * 400_000)
    with mock.patch.object(q, "clean_target_reason", wraps=q.clean_target_reason) as clean:
        assert q._shown_target_reason(entry, "cms") is None
    clean.assert_not_called()


def test_the_activity_feed_event_carries_it():
    events = q._activity([], {"FIND-A1": _action(_refused_entry())}, {"FIND-A1": "rebalancing"})
    (status_event,) = [e for e in events if e["type"] == "status"]
    assert status_event["targetReason"] == GROUNDED
    assert status_event["failureReason"] == TODAY


def test_a_dms_warranty_verdict_code_is_shown_too():
    """DMS's verdict_reason is a reason code (DMS warranty_rules.py), shown unchanged."""
    entry = _refused_entry(error_status=Decimal("422"),
                           failure_reason="DMS refused the request (HTTP 422).",
                           target_reason="miles_term_expired")
    assert _status(entry, target="dms", kind="submit_warranty_claim") == (
        "refused", "miles_term_expired", 422)


@pytest.mark.parametrize("target,status", [
    ("cms", 400), ("cms", 409), ("cms", 422), ("cms", 410),
    ("dms", 422),
])
def test_shown_for_each_allowed_target_and_status(target, status):
    entry = _refused_entry(error_status=Decimal(status))
    assert q._shown_target_reason(entry, target) == GROUNDED


@pytest.mark.parametrize("target,status", [
    ("cms", 401), ("cms", 403), ("cms", 404), ("cms", 405), ("cms", 415),
    ("cms", 408), ("cms", 425), ("cms", 429),
    ("dms", 400), ("dms", 409), ("dms", 403),
    ("retail", 409), ("vehicle-command", 409), ("adp", 422), ("none", 409), (None, 409), (7, 409),
])
def test_never_shown_for_other_targets_or_statuses(target, status):
    entry = _refused_entry(error_status=Decimal(status))
    assert q._shown_target_reason(entry, target) is None
    if isinstance(target, str):
        assert _status(entry, target=target)[1] == TODAY


# ── Fallback to today's sentence ────────────────────────────────────────────

def test_no_target_reason_falls_back_to_failure_reason():
    assert _status(_refused_entry(target_reason=None)) == ("refused", TODAY, 409)


@pytest.mark.parametrize("bad", [
    "<b>Vehicle grounded</b>",
    "Vehicle\ngrounded",
    "Vehicle \u202egrounded",
    "Vehicle\u200b grounded",
    "Vehicle  grounded",           # not AVX's cleaned form (double space)
    " Vehicle grounded",           # untrimmed
    "x" * (q.TARGET_REASON_MAX + 1),
    "",
    123,
    ["Vehicle grounded"],
])
def test_text_that_isnt_avxs_cleaned_form_is_never_shown(bad):
    entry = _refused_entry(target_reason=bad)
    assert _status(entry) == ("refused", TODAY, 409)
    assert q._public_audit(entry, "cms")["targetReason"] is None


@pytest.mark.parametrize("over", [
    {"error_status": Decimal("503")},
    {"error_status": None},
    {"error_status": True},
    {"failure_kind": "executor_terminal_error"},
    {"to_status": "failed"},
])
def test_target_reason_outside_a_4xx_refusal_is_never_shown(over):
    entry = _refused_entry(**over)
    assert q._public_audit(entry, "cms")["targetReason"] is None
    assert q._shown_target_reason(entry, "cms") is None


def test_a_failed_item_keeps_its_failure_reason():
    entry = _refused_entry(to_status="failed", failure_kind="executor_exhausted_retries",
                           error_status=Decimal("503"),
                           failure_reason="CMS was unavailable (HTTP 503) after 3 attempts.")
    assert _status(entry, status="failed") == (
        "failed", "CMS was unavailable (HTTP 503) after 3 attempts.", 503)


def test_a_guardrail_block_keeps_its_guardrail_sentence():
    entry = _refused_entry(guardrail="G2", error_status=None,
                           failure_reason="Blocked: grounding a vehicle needs a fleet operator.")
    assert _status(entry) == ("blocked", "Blocked: grounding a vehicle needs a fleet operator.", None)
    assert q._public_audit(entry, "cms")["targetReason"] is None


def test_a_guardrail_entry_never_shows_target_text_even_with_a_4xx():
    """Schema-invalid (a guardrail never sends the Action), so it can only come from a
    writer that bypassed AVX's builder; the guardrail check alone stops it here."""
    entry = _refused_entry(guardrail="G2")
    assert q._shown_target_reason(entry, "cms") is None
    assert q._public_audit(entry, "cms")["targetReason"] is None


def test_an_entry_with_no_failure_reason_shows_the_target_sentence_rather_than_no_reason():
    """A target_reason on its own is still the target's words: better than NO_REASON."""
    assert _status(_refused_entry(failure_reason=None))[1] == GROUNDED


# ── The cleaning rules (same as AVX's; cross-repo pin in the storage pin file) ──

@pytest.mark.parametrize("raw,expected", [
    (GROUNDED, GROUNDED),
    ("Vehicle X\nis\tgrounded.", "Vehicle X is grounded."),
    ("a\u202eb\u200bc", "abc"),
    ("<i>x</i>", None),
    ("x" * q.TARGET_REASON_MAX, "x" * q.TARGET_REASON_MAX),
    ("x" * (q.TARGET_REASON_MAX + 1), None),
    (None, None),
    (" " * q.TARGET_REASON_MAX_INPUT + "x", None),
])
def test_clean_target_reason(raw, expected):
    assert q.clean_target_reason(raw) == expected
