# SPDX-License-Identifier: Apache-2.0
"""Security review p223 cycle 1 suggestions S1-S3 (SDV OTA v1a, recall link).

S1  ``cohort.model`` must equal the campaign ``model`` at create and after every edit (COHORT_MODEL_MISMATCH, 400),
    so the release, bundle-model and recall-coverage checks on ``model`` describe the cars actually offered.
S2  ``recall_link.model_covered`` compares only ASCII index models (Unicode ``upper()`` folds "ı" to "I").
S3  ``request_start`` re-runs ``check_recall_link`` for a row with ``recallCampaignId`` before any assignment write,
    with the create-time refusal codes.

Mutations this file catches:
  M-S1a  drop check_cohort_model from create_campaign    -> test_create_refuses_cohort_model_mismatch
  M-S1b  drop check_cohort_model from update_campaign    -> test_update_refuses_cohort_model_mismatch
  M-S2   drop ``m.isascii() and`` in model_covered       -> test_non_ascii_index_model_does_not_cover
  M-S3   drop the recall re-check in request_start       -> test_request_start_refuses_withdrawn_or_rescoped_recall
"""
from __future__ import annotations

import json

import pytest

import services.ota.api as api
from services.ota import transitions as t
from services.ota.approvals import OtaRefused
from services.ota.recall_link import RecallLinkRefused, check_recall_link, model_covered
from services.ota.tests.fakes import (NOW_MS, OPERATOR_A, RECALL_MODEL, api_event, campaign_body, campaign_row,
                                      recall_body, recall_index_bytes, use_recall_model)

H_MS = 3600 * 1000


# ── S1: cohort.model == model ────────────────────────────────────────────────

@pytest.mark.parametrize("cohort", [
    {"model": "meridian-x9", "currentVersions": {}, "vins": []},
    {"model": "MERIDIAN-M1", "currentVersions": {}, "vins": []},   # case differs: the registry match is exact
    {"currentVersions": {}, "vins": []},
    {"model": None},
    "meridian-m1",
], ids=["other-model", "case", "no-model", "null-model", "not-an-object"])
def test_create_refuses_cohort_model_mismatch(deps, cohort):
    """M-S1a."""
    with pytest.raises(OtaRefused) as e:
        t.create_campaign(deps, OPERATOR_A, campaign_body(cohort=cohort))
    assert e.value.code == "COHORT_MODEL_MISMATCH"
    assert deps.campaigns.writes == []


def test_create_with_matching_cohort_model_passes(deps):
    row = t.create_campaign(deps, OPERATOR_A, campaign_body())
    assert row["cohort"]["model"] == row["model"] == "meridian-m1"


def test_recall_create_refuses_cohort_of_another_model_before_the_index(deps):
    """The recall covers the campaign model; a cohort of another thing type would get the rows. Refused first."""
    use_recall_model(deps)

    def read():
        raise AssertionError("index read for a cohort that cannot be offered")
    deps.read_recall_index = read
    body = recall_body()
    body["cohort"] = dict(body["cohort"], model="meridian-m1")
    with pytest.raises(OtaRefused) as e:
        t.create_campaign(deps, OPERATOR_A, body)
    assert e.value.code == "COHORT_MODEL_MISMATCH" and deps.campaigns.writes == []


@pytest.mark.parametrize("status", ["CREATED", "START_REQUESTED"])
def test_update_refuses_cohort_model_mismatch(deps, status):
    """M-S1b: an edit cannot move the cohort to another model."""
    deps.campaigns.seed(campaign_row(status, startRequest={"contentHash": "h"} if status == "START_REQUESTED"
                                     else None))
    cohort = dict(campaign_row(status)["cohort"], model="meridian-x9")
    with pytest.raises(OtaRefused) as e:
        t.update_campaign(deps, OPERATOR_A, "camp-1", {"cohort": cohort})
    assert e.value.code == "COHORT_MODEL_MISMATCH"
    assert deps.campaigns.writes == []
    assert deps.campaigns.item(campaignId="camp-1")["cohort"]["model"] == "meridian-m1"


def test_update_with_matching_cohort_model_passes(deps):
    deps.campaigns.seed(campaign_row("CREATED"))
    cohort = dict(campaign_row("CREATED")["cohort"], vins=["MER00000000000101"])
    t.update_campaign(deps, OPERATOR_A, "camp-1", {"cohort": cohort})
    assert deps.campaigns.item(campaignId="camp-1")["cohort"]["vins"] == ["MER00000000000101"]


def test_cohort_model_mismatch_is_400_through_the_api(monkeypatch, deps):
    monkeypatch.setattr(api, "_deps", deps)
    monkeypatch.delenv("OTA_CORS_ALLOWED_ORIGIN", raising=False)
    body = campaign_body(cohort={"model": "meridian-x9", "currentVersions": {}, "vins": []})
    resp = api.handler(api_event("POST", f"{api.P}/campaigns", OPERATOR_A, body=body), None)
    assert (resp["statusCode"], json.loads(resp["body"])["error"]) == (400, "COHORT_MODEL_MISMATCH")
    assert deps.campaigns.writes == []


# ── S2: ASCII-only model comparison ──────────────────────────────────────────

@pytest.mark.parametrize("index_model,thing_type", [
    ("Azımuth", "MERIDIAN-AZIMUTH"),      # dotless i: "ı".upper() == "I"
    ("Straße", "MERIDIAN-STRASSE"),       # "ß".upper() == "SS"
    ("ﬁeld", "MERIDIAN-FIELD"),           # ligature: "ﬁ".upper() == "FI"
])
def test_non_ascii_index_model_does_not_cover(index_model, thing_type):
    """M-S2: without the ASCII guard each of these folds onto an ASCII thing type and covers it."""
    assert index_model.upper() == thing_type.removeprefix("MERIDIAN-")   # the collision is real
    assert model_covered([index_model], thing_type) is False
    idx = recall_index_bytes([{"campaign_id": "25V-001", "recall_class": "safety", "models": [index_model]}])
    with pytest.raises(RecallLinkRefused) as e:
        check_recall_link(lambda: idx, NOW_MS, "25V-001", thing_type)
    assert e.value.code == "RECALL_MODEL_MISMATCH"


def test_ascii_model_beside_a_non_ascii_one_still_covers():
    assert model_covered(["Straße", "Azimuth"], RECALL_MODEL) is True


# ── S3: the recall link is re-checked at request_start ───────────────────────

def _recall_row(deps, index: bytes | None = None) -> None:
    use_recall_model(deps, index=index)
    t.create_campaign(deps, OPERATOR_A, recall_body())
    deps.campaigns.writes.clear()


def test_request_start_with_a_still_issued_recall_passes(deps):
    _recall_row(deps)
    t.request_start(deps, OPERATOR_A, "camp-1")
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_START_REQUESTED


@pytest.mark.parametrize("later_index,code", [
    (recall_index_bytes([{"campaign_id": "25V-002", "recall_class": "safety", "models": ["Azimuth"]}]),
     "RECALL_NOT_FOUND"),                                                      # withdrawn
    (recall_index_bytes([{"campaign_id": "25V-001", "recall_class": "safety", "models": ["Windrose"]}]),
     "RECALL_MODEL_MISMATCH"),                                                 # re-scoped off this model
    (recall_index_bytes(computed_at_ms=NOW_MS - 27 * H_MS), "RECALL_SOURCE_UNAVAILABLE"),   # stale
    (b"{", "RECALL_SOURCE_UNAVAILABLE"),                                       # malformed
], ids=["withdrawn", "rescoped", "stale", "malformed"])
def test_request_start_refuses_withdrawn_or_rescoped_recall(deps, later_index, code):
    """M-S3: the create-time codes, nothing written to S3 or the row, the cohort registry never read."""
    _recall_row(deps)
    deps.read_recall_index = lambda: later_index
    with pytest.raises(RecallLinkRefused) as e:
        t.request_start(deps, OPERATOR_A, "camp-1")
    assert e.value.code == code
    assert deps.assignments.waves == {} and deps.assignments.remainders == {}
    assert deps.campaigns.writes == []
    assert deps.cohort_source.calls == []
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_CREATED


def test_request_start_with_recall_and_no_reader_refused(deps):
    _recall_row(deps)
    deps.read_recall_index = None
    with pytest.raises(RecallLinkRefused) as e:
        t.request_start(deps, OPERATOR_A, "camp-1")
    assert e.value.code == "RECALL_SOURCE_UNAVAILABLE"
    assert deps.assignments.waves == {} and deps.campaigns.writes == []


def test_request_start_without_recall_never_reads_the_index(deps):
    def read():
        raise AssertionError("index read without a recall link")
    deps.read_recall_index = read
    deps.campaigns.seed(campaign_row("CREATED"))
    t.request_start(deps, OPERATOR_A, "camp-1")
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_START_REQUESTED


def test_request_start_recall_refusal_is_409_through_the_api(monkeypatch, deps):
    monkeypatch.setattr(api, "_deps", deps)
    monkeypatch.delenv("OTA_CORS_ALLOWED_ORIGIN", raising=False)
    _recall_row(deps)
    deps.read_recall_index = lambda: recall_index_bytes([])
    resp = api.handler(api_event("POST", f"{api.P}/campaigns/{{campaignId}}/start-request", OPERATOR_A,
                                 path_params={"campaignId": "camp-1"}), None)
    assert (resp["statusCode"], json.loads(resp["body"])["error"]) == (409, "RECALL_NOT_FOUND")
    assert deps.assignments.waves == {}
