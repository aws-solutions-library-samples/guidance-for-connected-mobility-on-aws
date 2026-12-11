"""Population-API contract test (task 8.3a, brief § 2).

Invokes the real index.handler for every population route on fixed inputs.

  UPDATE_POPULATION_CONTRACT=1 pytest ... test_population_contract.py
      → regenerates modules/connected_services_ui/src/api/__fixtures__/population-contract.json

  pytest ... test_population_contract.py
      → asserts the fixture matches handler output on the same fixed inputs.
"""
from __future__ import annotations

import contextlib
import datetime
import difflib
import json
import os
import pathlib
import urllib.request
from unittest.mock import MagicMock, patch

import pytest

from services.fleet_intelligence.tests.test_maker_scope import (
    _AVX_START_202, _CAMPAIGNS_CACHE_KEY, _CS_CLAIMS, _FakeAvxResponse, _FakeS3,
    _HEALTH_ROLLUP_CACHE_KEY, _PE_CLAIMS, _PATTERNS_CACHE_KEY, _SIGNALS_CACHE_KEY,
    _TEST_INVESTIGATION_ID, _TEST_OUTPUT_LOC, _THREAD_LIST_CACHE_KEY,
    _event, _full_key, _valid_investigation_finding, _valid_pattern_row, _valid_thread_item,
)

# ---------------------------------------------------------------------------
# Fixed clock — all timestamps stable across regeneration runs
# ---------------------------------------------------------------------------

_CI_NOW = datetime.datetime(2026, 10, 5, 2, 0, 0, tzinfo=datetime.timezone.utc)
_CI_COMPUTED_AT = "2026-10-05T01:00:00+00:00"       # 1 h before CI_NOW → fresh

# ---------------------------------------------------------------------------
# Fixture path (relative to this file → repo root → modules/...)
# ---------------------------------------------------------------------------

_FIXTURE_PATH = (
    pathlib.Path(__file__).parents[3]
    / "modules" / "connected_services_ui" / "src"
    / "api" / "__fixtures__" / "population-contract.json"
)

# ---------------------------------------------------------------------------
# S3 artifact helpers — use _CI_COMPUTED_AT so computedAt is stable
# ---------------------------------------------------------------------------

def _art(key: str, rows: list[dict], **extra) -> dict:
    body = {"computedAt": _CI_COMPUTED_AT, "data": rows, **extra}
    return {_full_key(key): json.dumps(body).encode()}


# ---------------------------------------------------------------------------
# Investigation row fixtures with fixed timestamps
# ---------------------------------------------------------------------------

_INV_QUEUED = {
    "investigation_id": _TEST_INVESTIGATION_ID, "pattern_id": "pat-test-001",
    "status": "queued", "requested_at": "2026-10-05T01:50:00+00:00",
}
_INV_STALE = {
    "investigation_id": _TEST_INVESTIGATION_ID, "pattern_id": "pat-test-001",
    "status": "running",
    "requested_at": "2026-10-04T23:00:00+00:00",
    "started_at": "2026-10-04T23:00:00+00:00",
}
_INV_COMPLETED = {
    "investigation_id": _TEST_INVESTIGATION_ID, "pattern_id": "pat-test-001",
    "status": "completed", "requested_at": "2026-10-05T00:30:00+00:00",
    "finding_id": "FIND-test-0001",
}

# AVX `lambdas/api-avx-findings/handler.py` `_second_engineer_refusal` 409 bodies, verbatim.
# The maker passes only the code and the status on; the `reason` sentence must not reach CS.
_AVX_409_SECOND_ENGINEER = {
    "error": "second_engineer_required",
    "reason": "A campaign is issued by a second product engineer, not the engineer who decided it.",
}
_AVX_409_DECIDER_NOT_RECORDED = {
    "error": "decider_not_recorded",
    "reason": ("The decision behind this draft doesn't record its engineer, so a second engineer "
               "can't be confirmed."),
}

# ---------------------------------------------------------------------------
# Issue-kind Finding fixture
# ---------------------------------------------------------------------------

def _valid_issue_finding() -> dict:
    from services.fleet_intelligence import maker as _mk  # noqa: PLC0415
    fk = _mk.compute_finding_key(agent_id="agent-fi-quality",
                                 scope_field="population_id", scope_value="meridian-motors",
                                 finding_kind="quality.issue", subject_key="thr-test-001/issue")
    return {
        "finding_id": "FIND-issue-0001", "finding_key": fk,
        "agent_id": "agent-fi-quality", "finding_kind": "quality.issue",
        "scope": {"population_id": "meridian-motors"},
        "recommended_action": {"action_kind": "issue_recall", "target_system": "adp", "parameters": {}},
    }


# ---------------------------------------------------------------------------
# Contract invoke — controls utcnow; mirrors _invoke from test_maker_scope
# ---------------------------------------------------------------------------

def _ci(
    event: dict,
    *,
    s3_objects: dict | None = None,
    inv_rows: list[dict] | None = None,
    findings: list[dict] | None = None,
    thread_items: list[dict] | None = None,
    avx_response: dict | None = None,
    avx_status: int = 200,
) -> dict:
    """Invoke index.handler with a fixed clock and all AWS clients stubbed."""
    from services.fleet_intelligence import (  # noqa: PLC0415
        adp_rollup as ar, index, lifecycle_cache as lc, maker as mk,
    )

    # investigations table
    inv_map = {r["investigation_id"]: r for r in (inv_rows or [])}
    inv_t = MagicMock()
    inv_t.get_item.side_effect = lambda **kw: (
        {"Item": inv_map[kw["Key"]["investigation_id"]]}
        if kw.get("Key", {}).get("investigation_id") in inv_map else {}
    )

    # findings table — returns all; Python filter picks by finding_key
    find_t = MagicMock()
    find_t.query.return_value = {"Items": findings or []}

    # thread table
    thread_list = thread_items or []
    thread_t = MagicMock()
    thread_t.get_item.side_effect = lambda **kw: (
        {"Item": thread_list[0]} if thread_list else {}
    )
    thread_t.query.return_value = {"Items": thread_list[:1]}

    s3 = _FakeS3(s3_objects or {})
    opener = (
        MagicMock(return_value=_FakeAvxResponse(avx_response, avx_status))
        if avx_response is not None
        else MagicMock(side_effect=AssertionError("unexpected AVX call"))
    )
    env = {
        "ATHENA_OUTPUT_LOC": _TEST_OUTPUT_LOC,
        "AVX_API_ENDPOINT": "https://avx.test.invalid/staging",
    }
    patches = [
        patch.object(index, "_table", return_value=MagicMock()),
        patch.object(index, "_scan_cost_rows", return_value=[]),
        patch.object(mk, "_thread_table", return_value=thread_t),
        patch.object(mk, "_investigations_table", return_value=inv_t),
        patch.object(mk, "_findings_table", return_value=find_t),
        patch.object(lc, "_client", lambda _c: s3),
        patch.object(ar, "utcnow", lambda: _CI_NOW),
        patch.dict(os.environ, env),
        patch.object(urllib.request.OpenerDirector, "open", opener),
    ]
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        if "headers" not in event:
            event = {**event, "headers": {"Authorization": "Bearer test-pe-token"}}
        return index.handler(event, None)


# ---------------------------------------------------------------------------
# Build contract
# ---------------------------------------------------------------------------

def _e(method: str, path: str, *, claims=None, pp=None, qs=None, body=None) -> dict:
    return _event(method, path, claims=claims or _PE_CLAIMS,
                  path_params=pp or {}, qs=qs or {}, body=body)


def _entry(resp: dict) -> dict:
    return {"status": resp["statusCode"], "body": json.loads(resp["body"])}


def _build_contract() -> dict:
    inv_finding = _valid_investigation_finding()
    issue_finding = _valid_issue_finding()
    all_findings = [inv_finding, issue_finding]

    p_s3 = _art(_PATTERNS_CACHE_KEY, [_valid_pattern_row()])
    sig_s3 = _art(_SIGNALS_CACHE_KEY, [{
        "codeFamily": "C0561", "cohortDimension": "build_window_2m",
        "cohortValue": "2026-02:2026-03", "rate30d": 0.05, "rate90d": 0.04,
        "riseRatio": 1.2, "events30d": 18, "vehiclesAffected30d": 15,
        "firstSignalDate": "2026-08-01", "parametersVersion": "1.0.0",
    }])
    hr_s3 = _art(_HEALTH_ROLLUP_CACHE_KEY, [
        {"cohortDimension": "model", "cohortValue": "Azimuth",
         "kindCounts": {"brakes": {"soon": 3}, "tires": {"attention": 1}}},
    ], totalManagedVins=2500)
    thr_s3 = _art(_THREAD_LIST_CACHE_KEY, [
        {"threadId": "thr-test-001", "status": "decided", "codeFamily": "P0AA",
         "causeDimension": "supplier_lot", "causeValue": "SUP-B/L-2024-07-CGA",
         "decidedAt": "2026-10-01T12:00:00+00:00", "decidedByKind": "engineer",
         "affectedVinsCount": 42},
    ])
    sw_s3 = _art(_CAMPAIGNS_CACHE_KEY, [
        {"campaignId": "MRD-SW-2026-001", "status": "approved",
         "releaseVersion": "v2.1.0", "targetModels": ["Azimuth"],
         "targetModelYearMin": 2024, "targetModelYearMax": 2025,
         "overTheAir": True, "affectedVinsCount": 42, "threadId": "thr-test-001",
         "createdAt": "2026-10-01T00:00:00+00:00"},
    ])

    _BASE = "/api/v1/fleet-intelligence/population"

    return {
        # Fault-patterns
        "patterns_ok": _entry(_ci(_e("GET", _BASE + "/patterns"), s3_objects=p_s3)),
        "patterns_unavailable": _entry(_ci(_e("GET", _BASE + "/patterns"))),
        "pattern_detail_ok": _entry(_ci(
            _e("GET", _BASE + "/patterns/{patternId}", pp={"patternId": "pat-test-001"}),
            s3_objects=p_s3,
        )),
        "pattern_detail_unavailable": _entry(_ci(
            _e("GET", _BASE + "/patterns/{patternId}", pp={"patternId": "pat-test-001"}),
            # No S3 seed → cache unavailable
        )),
        "pattern_detail_with_investigation": _entry(_ci(
            _e("GET", _BASE + "/patterns/{patternId}", pp={"patternId": "pat-test-001"}),
            s3_objects=p_s3,
            inv_rows=[
                {"investigation_id": "lock#pat-test-001",
                 "investigation_id_ref": _TEST_INVESTIGATION_ID},
                _INV_QUEUED,
            ],
        )),
        # Signals
        "signals_ok": _entry(_ci(_e("GET", _BASE + "/signals"), s3_objects=sig_s3)),
        "signals_unavailable": _entry(_ci(_e("GET", _BASE + "/signals"))),
        # Health rollup
        "health_rollup_ok": _entry(_ci(_e("GET", _BASE + "/health-rollup"), s3_objects=hr_s3)),
        "health_rollup_unavailable": _entry(_ci(_e("GET", _BASE + "/health-rollup"))),
        # Threads
        "threads_ok": _entry(_ci(_e("GET", _BASE + "/threads"), s3_objects=thr_s3)),
        "threads_unavailable": _entry(_ci(_e("GET", _BASE + "/threads"))),
        "thread_detail_ok": _entry(_ci(
            _e("GET", _BASE + "/threads/{threadId}", pp={"threadId": "thr-test-001"}),
            thread_items=[_valid_thread_item()],
        )),
        # Campaigns (software)
        "campaigns_ok": _entry(_ci(_e("GET", _BASE + "/campaigns/software"), s3_objects=sw_s3)),
        "campaigns_unavailable": _entry(_ci(_e("GET", _BASE + "/campaigns/software"))),
        # Investigations
        "investigation_queued": _entry(_ci(
            _e("GET", _BASE + "/investigations/{investigationId}",
               pp={"investigationId": _TEST_INVESTIGATION_ID}),
            inv_rows=[_INV_QUEUED],
        )),
        "investigation_failed_stale": _entry(_ci(
            _e("GET", _BASE + "/investigations/{investigationId}",
               pp={"investigationId": _TEST_INVESTIGATION_ID}),
            inv_rows=[_INV_STALE],
        )),
        "investigation_completed": _entry(_ci(
            _e("GET", _BASE + "/investigations/{investigationId}",
               pp={"investigationId": _TEST_INVESTIGATION_ID}),
            inv_rows=[_INV_COMPLETED],
            findings=[inv_finding],
        )),
        # POSTs — ok bodies
        "start_investigation_ok": _entry(_ci(
            _e("POST", _BASE + "/patterns/{patternId}/investigations",
               pp={"patternId": "pat-test-001"}, body={}),
            s3_objects=p_s3,
            avx_response=_AVX_START_202, avx_status=202,
        )),
        "decision_ok": _entry(_ci(
            _e("POST", _BASE + "/investigations/{investigationId}/decision",
               pp={"investigationId": _TEST_INVESTIGATION_ID},
               body={"optionId": "opt-1"}),
            findings=all_findings,
            avx_response={"action_id": "act-001",
                           "action_kind": "record_engineering_decision",
                           "status": "approved", "decision": "approved"},
        )),
        "decline_ok": _entry(_ci(
            _e("POST", _BASE + "/investigations/{investigationId}/decline",
               pp={"investigationId": _TEST_INVESTIGATION_ID},
               body={"reason": "Not reproducible"}),
            findings=all_findings,
            avx_response={"action_id": "act-002",
                           "action_kind": "record_engineering_decision",
                           "status": "declined", "decision": "declined"},
        )),
        "issue_ok": _entry(_ci(
            _e("POST", _BASE + "/threads/{threadId}/issue",
               pp={"threadId": "thr-test-001"}, body={}),
            findings=all_findings,
            avx_response={"action_id": "act-003", "action_kind": "issue_recall",
                           "status": "approved", "decision": "approved"},
        )),
        # One 403 and one 409/400
        "post_403_start_investigation": _entry(_ci(
            _event("POST", _BASE + "/patterns/{patternId}/investigations",
                   claims=_CS_CLAIMS, path_params={"patternId": "pat-test-001"}, body={}),
        )),
        "post_409_issue_no_draft": _entry(_ci(
            _e("POST", _BASE + "/threads/{threadId}/issue",
               pp={"threadId": "thr-no-draft-001"}, body={}),
            findings=[],
        )),
        # Two-person rule (AVX issue 2026-11-10-campaign-issue-two-person-rule): AVX's 409
        # bodies as `_second_engineer_refusal` sends them; the CS portal words both codes
        # (CMS issue 2026-11-10-cs-issue-refusal-wording).
        "post_409_issue_second_engineer_required": _entry(_ci(
            _e("POST", _BASE + "/threads/{threadId}/issue",
               pp={"threadId": "thr-test-001"}, body={}),
            findings=all_findings,
            avx_response=_AVX_409_SECOND_ENGINEER, avx_status=409,
        )),
        "post_409_issue_decider_not_recorded": _entry(_ci(
            _e("POST", _BASE + "/threads/{threadId}/issue",
               pp={"threadId": "thr-test-001"}, body={}),
            findings=all_findings,
            avx_response=_AVX_409_DECIDER_NOT_RECORDED, avx_status=409,
        )),
    }


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------

def test_population_api_contract_file_matches_handlers() -> None:
    """population-contract.json is the exact output of the real handlers on fixed inputs.

    Killed mutants:
    - data=null when unavailable (not empty list or 503)
    - investigation status correctly applied (queued/running/failed)
    - product-engineer 403 on write routes for connected-services
    - AVX responses projected through the allowlist
    """
    contract = _build_contract()

    if os.environ.get("UPDATE_POPULATION_CONTRACT") == "1":
        _FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _FIXTURE_PATH.write_text(
            json.dumps(contract, indent=2, ensure_ascii=False) + "\n"
        )
        pytest.skip(
            "population-contract.json regenerated — "
            "re-run without UPDATE_POPULATION_CONTRACT=1 to assert"
        )

    assert _FIXTURE_PATH.exists(), (
        f"population-contract.json not found at {_FIXTURE_PATH}.\n"
        "Run with UPDATE_POPULATION_CONTRACT=1 to generate it."
    )
    on_disk = json.loads(_FIXTURE_PATH.read_text())
    if contract != on_disk:
        diff = "\n".join(difflib.unified_diff(
            json.dumps(on_disk, indent=2).splitlines(),
            json.dumps(contract, indent=2).splitlines(),
            fromfile="on_disk", tofile="from_handlers", lineterm="",
        ))
        pytest.fail(
            "population-contract.json does not match handler output.\n"
            "Run with UPDATE_POPULATION_CONTRACT=1 to regenerate.\n\n"
            + diff
        )
