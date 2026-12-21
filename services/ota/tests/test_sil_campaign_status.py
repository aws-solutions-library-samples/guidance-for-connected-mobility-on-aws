# SPDX-License-Identifier: Apache-2.0
"""``POST /api/v1/ota/sil/campaign-status``: the SiL runner reads CMS's record of a bench campaign's install.

The runner posts suite ``candidate-install`` from this record, not from the bench's own report, so the route must
answer the runner only, for ``silRun`` campaigns only, and return nothing beyond the five contract fields.
"""
from __future__ import annotations

import json

import pytest

import services.ota.api as api
from services.ota.tests.fakes import (
    MANIFEST_RC,
    NOT_RUNNER_WITH_SCOPE,
    OPERATOR_A,
    OUTSIDER,
    RELEASE_A,
    RUNNER,
    api_event,
    campaign_row,
    user,
)

P = api.P
ROUTE = f"{P}/sil/campaign-status"
BENCH_VIN = "MER00000000000101"
CID = "sil-0123456789abcdef0123456789abcdef"
FIELDS = {"campaignId", "vin", "manifestSha256", "state", "reason"}
ADMIN = user("sub-admin", "platform-admin")


def _sil_row(**over) -> dict:
    row = campaign_row("RUNNING", campaignId=CID, channel="QA", manifestSha256=MANIFEST_RC, silRun=True,
                       cohort={"model": "Meridian", "vins": [BENCH_VIN]},
                       authorizations={"1": {"signature": "secret-ish"}})
    row.update(over)
    return row


def _status_row(**over) -> dict:
    row = {"vin": BENCH_VIN, "campaignId": CID, "state": "FAILED", "reasonCode": "VERIFY_SIGNATURE",
           "seq": 7, "offerId": "offer-1", "carTimeMs": 1, "updatedAtMs": 2, "progressPct": 100, "wave": 1,
           "perTarget": [{"targetId": "BMS", "state": "FAILED"}], "softwareCampaignId": "sw-1"}
    row.update(over)
    return row


class _Counting:
    """Wraps a fake table's ``get_item`` to record every read."""

    def __init__(self, table):
        self.calls: list[dict] = []
        self._inner = table.get_item

    def __call__(self, **kw):
        self.calls.append(kw)
        return self._inner(**kw)


@pytest.fixture(autouse=True)
def _wire(deps, monkeypatch):
    monkeypatch.setattr(api, "_deps", deps)
    yield


@pytest.fixture
def reads(deps, monkeypatch):
    camp, status = _Counting(deps.campaigns), _Counting(deps.vehicle_status)
    monkeypatch.setattr(deps.campaigns, "get_item", camp)
    monkeypatch.setattr(deps.vehicle_status, "get_item", status)
    return {"campaigns": camp.calls, "status": status.calls}


def _call(actor=RUNNER, body=None):
    resp = api.handler(api_event("POST", ROUTE, actor, body={"campaignId": CID} if body is None else body), None)
    return resp["statusCode"], json.loads(resp["body"])


# ── MUST 1: runner only ──────────────────────────────────────────────────────


@pytest.mark.parametrize("actor", [RELEASE_A, OPERATOR_A, OUTSIDER, ADMIN, *NOT_RUNNER_WITH_SCOPE],
                         ids=["release-manager", "operator", "outsider", "platform-admin", "user-access-scope",
                              "user-access-no-groups", "other-client", "id-token-shape", "runner-with-groups"])
def test_user_and_non_runner_tokens_refused_before_any_read(deps, reads, actor):
    deps.campaigns.seed(_sil_row())
    deps.vehicle_status.seed(_status_row())
    code, body = _call(actor)
    assert code == 403
    assert reads == {"campaigns": [], "status": []}


def test_function_refuses_non_runner_called_directly(deps, reads):
    """The function enforces the scope itself, not only the handler's pre-check."""
    from services.ota import approvals, sil
    deps.campaigns.seed(_sil_row())
    with pytest.raises(approvals.Forbidden):
        sil.get_sil_campaign_status(deps, ADMIN, {"campaignId": CID})
    assert reads == {"campaigns": [], "status": []}


# ── happy paths and MUST 4 ───────────────────────────────────────────────────


def test_runner_gets_exactly_the_five_fields(deps, reads):
    deps.campaigns.seed(_sil_row())
    deps.vehicle_status.seed(_status_row())
    code, body = _call()
    assert code == 200
    assert body == {"campaignId": CID, "vin": BENCH_VIN, "manifestSha256": MANIFEST_RC, "state": "FAILED",
                    "reason": "VERIFY_SIGNATURE"}
    assert set(body) == FIELDS
    assert reads["status"] == [{"Key": {"vin": BENCH_VIN, "campaignId": CID}, "ConsistentRead": True}]


def test_no_status_row_yet_is_200_with_nulls(deps):
    deps.campaigns.seed(_sil_row())
    code, body = _call()
    assert code == 200
    assert body == {"campaignId": CID, "vin": BENCH_VIN, "manifestSha256": MANIFEST_RC, "state": None,
                    "reason": None}


@pytest.mark.parametrize("reason", [None, ""], ids=["absent", "empty"])
def test_reason_null_when_absent_or_empty(deps, reason):
    deps.campaigns.seed(_sil_row())
    status = _status_row(state="INSTALLED")
    if reason is None:
        del status["reasonCode"]
    else:
        status["reasonCode"] = reason
    deps.vehicle_status.seed(status)
    code, body = _call()
    assert code == 200 and body["state"] == "INSTALLED" and body["reason"] is None


def test_status_row_of_another_vin_is_not_read(deps):
    deps.campaigns.seed(_sil_row())
    deps.vehicle_status.seed(_status_row(vin="MER00000000000102", state="INSTALLED"))
    code, body = _call()
    assert code == 200 and body["state"] is None


# ── MUST 2: SiL rows only; unknown campaign ──────────────────────────────────


@pytest.mark.parametrize("sil_run", ["absent", False, "true", 1], ids=str)
def test_non_sil_campaign_refused_without_status_read(deps, reads, sil_run):
    row = _sil_row()
    if sil_run == "absent":
        del row["silRun"]
    else:
        row["silRun"] = sil_run
    deps.campaigns.seed(row)
    deps.vehicle_status.seed(_status_row())
    code, body = _call()
    assert 400 <= code < 500 and body["error"] == "NOT_SIL_CAMPAIGN"
    assert reads["status"] == []


@pytest.mark.parametrize("over", [
    {"cohort": {"model": "Meridian", "vins": [BENCH_VIN, "MER00000000000102"]}},
    {"cohort": {"model": "Meridian", "vins": []}},
    {"cohort": None},
    {"manifestSha256": None},
    {"manifestSha256": "NOTHEX"},
], ids=["two-vins", "no-vins", "no-cohort", "no-manifest", "bad-manifest"])
def test_malformed_sil_row_refused_without_status_read(deps, reads, over):
    deps.campaigns.seed(_sil_row(**over))
    code, body = _call()
    assert 400 <= code < 500 and body["error"] == "NOT_SIL_CAMPAIGN"
    assert reads["status"] == []


def test_unknown_campaign_refused_not_found(deps, reads):
    code, body = _call()
    assert 400 <= code < 500 and body["error"] == "NOT_FOUND"
    assert reads["status"] == []


# ── MUST 3: malformed campaignId refused before any read ─────────────────────


@pytest.mark.parametrize("body", [{}, {"campaignId": ""}, {"campaignId": 7}, {"campaignId": "caf\u00e9"},
                                  {"campaignId": "a" * 200}, {"campaignId": "tab\there"}],
                         ids=["missing", "empty", "int", "non-ascii", "too-long", "control-char"])
def test_malformed_campaign_id_refused_before_any_read(deps, reads, body):
    deps.campaigns.seed(_sil_row())
    code, out = _call(body=body)
    assert code == 400
    assert reads == {"campaigns": [], "status": []}


def test_route_is_a_runner_route_in_dispatch():
    assert ("POST", ROUTE, api.RUNNER) in api.MUTATING_ROUTES


@pytest.mark.parametrize("cid", ["", 7, "caf\u00e9", "a" * 200, "tab\there"],
                         ids=["empty", "int", "non-ascii", "too-long", "control-char"])
def test_function_refuses_malformed_campaign_id_before_any_read(deps, reads, cid):
    """The function checks the id itself, not only the handler's generic body bounds."""
    from services.ota import approvals, sil
    deps.campaigns.seed(_sil_row())
    with pytest.raises(approvals.OtaRefused):
        sil.get_sil_campaign_status(deps, RUNNER, {"campaignId": cid})
    assert reads == {"campaigns": [], "status": []}
