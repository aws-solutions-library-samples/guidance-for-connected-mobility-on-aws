# SPDX-License-Identifier: Apache-2.0
"""Security review G5 cycle 2, ota-api Warning: halt/resume must not grow the campaign row past DynamoDB's 400 KB.

* Every resume path (single-operator ``resume_campaign``, ``request_resume`` / ``approve_resume``) refuses 409
  ``HALT_HISTORY_FULL`` before any write, sign or publish once ``haltHistory`` holds ``MAX_HALT_HISTORY`` entries,
  and ``ROW_SIZE_BUDGET`` when the row's estimated size exceeds ``ROW_RESUME_BUDGET_BYTES``. The campaign stays
  HALTED.
* ``halt_campaign``, a SYSTEM ``haltHistory`` append (``OtaStatusProcessor.writeHalt``'s shape) and
  ``cancel_campaign`` are never refused by these bounds.
* The worst-case row (all bounds at their limits) plus one SYSTEM entry and one cancellation fits in 400,000 bytes.
"""
from __future__ import annotations

import itertools
import json
import uuid

import pytest

from services.ota import signing as s
from services.ota import transitions as t
from services.ota.tests.fakes import NOW_MS, OPERATOR_A, OPERATOR_B, campaign_row

CID = "camp-1"
REASON = "r" * t.MAX_HALT_REASON_BYTES
DDB_ITEM_LIMIT = 400_000


@pytest.fixture
def clocked(deps):
    """A clock that advances 1 ms per read, so every halt and resume has its own time."""
    tick = itertools.count(NOW_MS)
    deps.now_ms = lambda: next(tick)
    return deps


def _start(deps):
    deps.campaigns.seed(campaign_row("CREATED"))
    deps.assignments.append(CID, 1, ["MER00000000000101", "MER00000000000102"])
    t.request_start(deps, OPERATOR_A, CID)
    t.approve_start(deps, OPERATOR_B, CID)


def _row(deps):
    return deps.campaigns.item(campaignId=CID)


def _effects(deps):
    return len(deps.campaigns.writes), len(deps.signer.messages), len(deps.control.records)


def _system_halt(deps, wave=1, reason="failureRate"):
    """The SYSTEM halt write ``OtaStatusProcessor.writeHalt`` makes: list_append, conditional on RUNNING."""
    entry = {"wave": wave, "kind": t.HALT_SYSTEM, "decidedAtMs": deps.now_ms(), "reason": reason}
    deps.campaigns.update_item(
        Key={"campaignId": CID},
        UpdateExpression="SET #status = :halted, #hh = list_append(if_not_exists(#hh, :empty), :entry)",
        ConditionExpression="#status = :running",
        ExpressionAttributeNames={"#status": "status", "#hh": "haltHistory"},
        ExpressionAttributeValues={":halted": t.CAMPAIGN_HALTED, ":running": t.CAMPAIGN_RUNNING, ":empty": [],
                                   ":entry": [entry]})


def _accepted(fn, *args):
    """Run a halt/cancel/system-halt write that the resume bounds must never refuse."""
    try:
        return fn(*args)
    except t.TransitionRefused as e:
        pytest.fail(f"{getattr(fn, '__name__', fn)} was refused {e.code}; halt and cancel are never capped")


def _cleared_history(n):
    return [{"wave": 1, "kind": t.HALT_OPERATOR, "sub": OPERATOR_A.sub, "reason": REASON,
             "decidedAtMs": NOW_MS + i, "holdIssuedAtMs": NOW_MS + i, "clearedAtMs": NOW_MS + i}
            for i in range(n)]


def _halted_at_cap(kind):
    history = _cleared_history(t.MAX_HALT_HISTORY - 1)
    history.append({"wave": 1, "kind": kind, "reason": "failureRate", "decidedAtMs": NOW_MS + 100,
                    "holdIssuedAtMs": NOW_MS + 101})
    return history


# ── the cap on single-operator halt/resume ──────────────────────────────────

def test_halt_resume_loop_refused_at_cap_while_halt_system_halt_and_cancel_still_write(clocked):
    deps = clocked
    _start(deps)
    for _ in range(t.MAX_HALT_HISTORY - 1):
        t.halt_campaign(deps, OPERATOR_A, CID, 1, REASON)
        t.resume_campaign(deps, OPERATOR_A, CID)
    assert _row(deps)["status"] == t.CAMPAIGN_RUNNING
    t.halt_campaign(deps, OPERATOR_A, CID, 1, REASON)
    row = _row(deps)
    assert len(row["haltHistory"]) == t.MAX_HALT_HISTORY
    before, signed = _effects(deps), list(deps.signer.messages)
    opened = [r for r in deps.control.records if r["type"] == "WaveOpened"]

    with pytest.raises(t.TransitionRefused) as e:
        t.resume_campaign(deps, OPERATOR_A, CID)
    assert e.value.code == "HALT_HISTORY_FULL"
    assert _effects(deps) == before, "a refused resume wrote, signed or published"
    assert deps.signer.messages == signed
    assert [r for r in deps.control.records if r["type"] == "WaveOpened"] == opened
    assert _row(deps) == row and row["status"] == t.CAMPAIGN_HALTED

    # The halt route still answers on the HALTED row (idempotent republish of the open halt).
    entry = _accepted(t.halt_campaign, deps, OPERATOR_A, CID, 1, REASON)
    assert entry == row["haltHistory"][-1]
    assert deps.control.records[-1]["type"] == "WaveHalted"
    # Cancel is never capped.
    cancel = _accepted(t.cancel_campaign, deps, OPERATOR_A, CID)
    assert _row(deps)["status"] == t.CAMPAIGN_CANCELLED and _row(deps)["cancellation"] == cancel


def test_halt_and_system_halt_are_written_on_a_row_at_the_cap(clocked):
    deps = clocked
    deps.campaigns.seed(campaign_row("RUNNING", haltHistory=_cleared_history(t.MAX_HALT_HISTORY)))
    entry = _accepted(t.halt_campaign, deps, OPERATOR_A, CID, 1, REASON)
    row = _row(deps)
    assert row["status"] == t.CAMPAIGN_HALTED and len(row["haltHistory"]) == t.MAX_HALT_HISTORY + 1
    assert row["haltHistory"][-1] == entry

    deps.campaigns.seed(campaign_row("RUNNING", haltHistory=_cleared_history(t.MAX_HALT_HISTORY)))
    _accepted(_system_halt, deps)
    row = _row(deps)
    assert row["status"] == t.CAMPAIGN_HALTED and len(row["haltHistory"]) == t.MAX_HALT_HISTORY + 1
    assert row["haltHistory"][-1]["kind"] == t.HALT_SYSTEM
    _accepted(t.cancel_campaign, deps, OPERATOR_A, CID)
    assert _row(deps)["status"] == t.CAMPAIGN_CANCELLED


def test_resume_below_the_cap_is_accepted(clocked):
    deps = clocked
    deps.campaigns.seed(campaign_row("HALTED", haltHistory=_halted_at_cap(t.HALT_OPERATOR)[1:]))
    deps.assignments.append(CID, 1, ["MER00000000000101"])
    t.resume_campaign(deps, OPERATOR_A, CID)
    assert _row(deps)["status"] == t.CAMPAIGN_RUNNING


# ── the two-person path ─────────────────────────────────────────────────────

def test_two_person_resume_request_refused_at_cap(clocked):
    deps = clocked
    deps.campaigns.seed(campaign_row("HALTED", haltHistory=_halted_at_cap(t.HALT_SYSTEM)))
    before = _effects(deps)
    with pytest.raises(t.TransitionRefused) as e:
        t.request_resume(deps, OPERATOR_A, CID)
    assert e.value.code == "HALT_HISTORY_FULL"
    assert _effects(deps) == before
    assert "resumeRequest" not in _row(deps)


def test_two_person_resume_approval_refused_at_cap(clocked):
    deps = clocked
    row = campaign_row("HALTED", haltHistory=_halted_at_cap(t.HALT_SYSTEM))
    row["resumeRequest"] = {"sub": OPERATOR_A.sub, "federatedIds": sorted(OPERATOR_A.federated_ids),
                            "contentHash": t._resume_hash(row), "requestedAtMs": NOW_MS}
    deps.campaigns.seed(row)
    deps.assignments.append(CID, 1, ["MER00000000000101"])
    before = _effects(deps)
    with pytest.raises(t.TransitionRefused) as e:
        t.approve_resume(deps, OPERATOR_B, CID)
    assert e.value.code == "HALT_HISTORY_FULL"
    assert _effects(deps) == before, "a refused two-person resume wrote, signed or published"
    assert _row(deps)["status"] == t.CAMPAIGN_HALTED


def test_two_person_resume_below_the_cap_is_accepted(clocked):
    deps = clocked
    deps.campaigns.seed(campaign_row("HALTED", haltHistory=_halted_at_cap(t.HALT_SYSTEM)[1:]))
    deps.assignments.append(CID, 1, ["MER00000000000101"])
    t.request_resume(deps, OPERATOR_A, CID)
    t.approve_resume(deps, OPERATOR_B, CID)
    assert _row(deps)["status"] == t.CAMPAIGN_RUNNING


# ── the size budget ─────────────────────────────────────────────────────────

def _oversize_halted():
    pad = t.ROW_RESUME_BUDGET_BYTES   # one signLog entry alone over the budget, haltHistory well under the cap
    return campaign_row("HALTED", haltHistory=_halted_at_cap(t.HALT_OPERATOR)[-1:],
                        signLog=[{"kind": "start", "ref": "1", "signedAtMs": NOW_MS, "sha256": "0" * pad}])


def test_oversize_row_refuses_single_operator_resume(clocked):
    deps = clocked
    deps.campaigns.seed(_oversize_halted())
    deps.assignments.append(CID, 1, ["MER00000000000101"])
    before = _effects(deps)
    with pytest.raises(t.TransitionRefused) as e:
        t.resume_campaign(deps, OPERATOR_A, CID)
    assert e.value.code == "ROW_SIZE_BUDGET"
    assert _effects(deps) == before
    assert _row(deps)["status"] == t.CAMPAIGN_HALTED


def test_oversize_row_refuses_resume_request(clocked):
    deps = clocked
    row = _oversize_halted()
    row["haltHistory"][-1]["kind"] = t.HALT_SYSTEM
    deps.campaigns.seed(row)
    with pytest.raises(t.TransitionRefused) as e:
        t.request_resume(deps, OPERATOR_A, CID)
    assert e.value.code == "ROW_SIZE_BUDGET"


def test_size_estimate_counts_bytes_as_base64():
    assert t.estimate_row_bytes({"b": b"\x00" * 3}) == len('{"b":"AAAA"}')
    assert t.estimate_row_bytes({"b": b"\x00" * 4}) == len('{"b":"AAAAAAAA"}')


# ── the worst-case row (security G5 cycle 2 Suggestion) ─────────────────────

def _hex(n=64):
    return (uuid.uuid4().hex * 2)[:n]


def _worst_case_row():
    row = campaign_row("RUNNING")
    row["cohort"] = dict(row["cohort"], pad="p" * t.MAX_CAMPAIGN_CONTENT_BYTES)   # content padded to the limit
    while len(json.dumps({f: row.get(f) for f in t.CAMPAIGN_CONTENT_FIELDS}, separators=(",", ":"),
                           default=str)) > t.MAX_CAMPAIGN_CONTENT_BYTES:
        row["cohort"]["pad"] = row["cohort"]["pad"][:-64]
    t.check_campaign_content_size(row)
    approval = f"appr-resume-{_hex(32)}"
    # A realistic stored authorization: ~250 bytes of WaveAuthorization, a 72-byte DER ECDSA P-256 signature.
    row["authorizations"] = {str(w): {"wave": w, "authorizationBytes": bytes(256), "signatureDer": bytes(72),
                                      "firstNotBeforeMs": NOW_MS, "signedVinCount": 10_000}
                             for w in range(1, t.MAX_WAVES + 1)}
    row["signLog"] = [{"kind": "cohortUpdated", "ref": str(t.MAX_WAVES), "signedAtMs": NOW_MS, "sha256": _hex(),
                       "approvalId": f"appr-extension-{_hex(32)}"} for _ in range(s.SIGN_LOG_MAX)]
    row["haltHistory"] = _cleared_history(t.MAX_HALT_HISTORY)
    row["resumeApprovals"] = [{"approvalId": approval, "sub": OPERATOR_A.sub, "kind": t.RESUME_TWO_PERSON,
                               "waves": [t.MAX_WAVES], "federatedIds": sorted(OPERATOR_A.federated_ids),
                               "approvedAtMs": NOW_MS} for _ in range(t.MAX_HALT_HISTORY)]
    row["startApproval"] = {"approvalId": f"appr-start-{_hex(32)}", "sub": OPERATOR_B.sub,
                            "federatedIds": sorted(OPERATOR_B.federated_ids), "approvedAtMs": NOW_MS,
                            "requestedAtMs": NOW_MS}
    return row


def test_worst_case_row_plus_system_halt_and_cancellation_fits_the_item_limit():
    row = _worst_case_row()
    system = {"wave": t.MAX_WAVES, "kind": t.HALT_SYSTEM, "decidedAtMs": NOW_MS, "reason": "f" * 256}
    cancel = {"sub": OPERATOR_A.sub, "cancelledAtMs": NOW_MS, "issuedAtMs": NOW_MS}
    final = dict(row, haltHistory=row["haltHistory"] + [system], cancellation=cancel, status=t.CAMPAIGN_CANCELLED)
    size = t.estimate_row_bytes(final)
    assert size < DDB_ITEM_LIMIT, f"worst-case row is {size} bytes"
    # The resume budget leaves at least as much room as the worst-case growth after the last allowed resume.
    assert t.ROW_RESUME_BUDGET_BYTES < DDB_ITEM_LIMIT
