# SPDX-License-Identifier: Apache-2.0
"""Issue 2026-12-14-ota-api-accepts-waves-without-wave-number (prompt 287).

Every ``waves[i]`` must carry ``wave == i + 1``. Assignments are stored by position and the sync app loads only
entries that name their ``wave``, so an entry without it used to be accepted, signed and started, and then reached
no car. The API now refuses it (400 ``INVALID_WAVES``) at create, at edit and at start.
"""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from services.ota import api, cohort, transitions
from services.ota.approvals import OTA_CAMPAIGN_OPERATOR
from services.ota.tests.fakes import OPERATOR_A, RELEASE_B, api_event, campaign_body, campaign_row, signed_messages, user

OPERATOR = user("op-1", OTA_CAMPAIGN_OPERATOR)

BAD_WAVES = {
    "no-wave": [{"size": 1, "ratePerSecond": 5}],
    "second-without-wave": [{"wave": 1, "size": 2, "ratePerSecond": 5}, {"size": 3, "ratePerSecond": 5}],
    "starts-at-zero": [{"wave": 0, "size": 2}, {"wave": 1, "size": 3}],
    "out-of-order": [{"wave": 2, "size": 2}, {"wave": 1, "size": 3}],
    "repeated": [{"wave": 1, "size": 2}, {"wave": 1, "size": 3}],
    "gap": [{"wave": 1, "size": 2}, {"wave": 3, "size": 3}],
    "string": [{"wave": "1", "size": 2}],
    "bool": [{"wave": True, "size": 2}],
    "fraction": [{"wave": Decimal("1.5"), "size": 2}],
    "null": [{"wave": None, "size": 2}],
}


@pytest.mark.parametrize("waves", BAD_WAVES.values(), ids=BAD_WAVES.keys())
def test_wave_sizes_refuses_entries_without_their_position(waves):
    with pytest.raises(cohort.CohortRefused) as e:
        cohort.wave_sizes(waves)
    assert e.value.code == "INVALID_WAVES"


def test_wave_sizes_accepts_numbered_waves_including_dynamodb_decimals():
    assert cohort.wave_sizes([{"wave": 1, "size": 2}, {"wave": Decimal(2), "size": Decimal(3)}]) == [2, 3]


@pytest.mark.parametrize("waves", BAD_WAVES.values(), ids=BAD_WAVES.keys())
def test_create_refuses_unnumbered_waves_with_400_and_writes_nothing(deps, monkeypatch, waves):
    monkeypatch.setattr(api, "_deps", deps)
    body = json.loads(json.dumps(campaign_body(waves=waves), default=str))
    if waves is BAD_WAVES["fraction"]:
        body["waves"][0]["wave"] = 1.5   # JSON has no Decimal
    out = api.handler(api_event("POST", f"{api.P}/campaigns", OPERATOR, body=body), None)
    assert out["statusCode"] == 400, out
    assert json.loads(out["body"])["error"] == "INVALID_WAVES"
    assert deps.campaigns.writes == []


def test_create_still_accepts_numbered_waves(deps):
    row = transitions.create_campaign(deps, OPERATOR, campaign_body())
    assert [w["wave"] for w in row["waves"]] == [1, 2]


def test_edit_refuses_unnumbered_waves(deps):
    deps.campaigns.seed(campaign_row("CREATED"))
    with pytest.raises(cohort.CohortRefused) as e:
        transitions.update_campaign(deps, OPERATOR, "camp-1", {"waves": BAD_WAVES["no-wave"]})
    assert e.value.code == "INVALID_WAVES"
    assert deps.campaigns.writes == []


# ── stored rows written before the check (review p287 c1 W2) ──────────────────

LEGACY_WAVES = [{"size": 2, "ratePerSecond": 5}, {"size": 3, "ratePerSecond": 5}]


def test_start_request_refuses_a_stored_created_row_without_wave_numbers(deps):
    deps.campaigns.seed(campaign_row("CREATED", waves=LEGACY_WAVES))
    with pytest.raises(cohort.CohortRefused) as e:
        transitions.request_start(deps, OPERATOR_A, "camp-1")
    assert e.value.code == "INVALID_WAVES"
    assert deps.assignments.waves == {} and deps.campaigns.writes == []
    assert deps.campaigns.item(campaignId="camp-1")["status"] == "CREATED"


def test_start_approval_refuses_a_stored_start_requested_row_without_wave_numbers(deps, monkeypatch):
    deps.campaigns.seed(campaign_row("CREATED", waves=list(LEGACY_WAVES)))
    # Requested before this check existed: the old size-only wave_sizes.
    strict = cohort.wave_sizes
    monkeypatch.setattr(cohort, "wave_sizes", lambda waves: [int(w["size"]) for w in waves])
    transitions.request_start(deps, OPERATOR_A, "camp-1")
    monkeypatch.setattr(cohort, "wave_sizes", strict)
    assert deps.campaigns.item(campaignId="camp-1")["status"] == "START_REQUESTED"
    writes = len(deps.campaigns.writes)
    with pytest.raises(cohort.CohortRefused) as e:
        transitions.approve_start(deps, RELEASE_B, "camp-1")
    assert e.value.code == "INVALID_WAVES"
    assert len(deps.campaigns.writes) == writes and signed_messages(deps) == []
    assert deps.campaigns.item(campaignId="camp-1")["status"] == "START_REQUESTED"


def test_a_running_row_without_wave_numbers_can_still_be_cancelled(deps):
    deps.campaigns.seed(campaign_row("RUNNING", waves=list(LEGACY_WAVES)))
    transitions.cancel_campaign(deps, OPERATOR_A, "camp-1")
    assert deps.campaigns.item(campaignId="camp-1")["status"] == "CANCELLED"
