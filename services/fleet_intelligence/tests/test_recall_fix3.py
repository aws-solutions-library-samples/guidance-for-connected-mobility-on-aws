"""Round-3 B1 fixes (general review cycle 3): G6-21 row types per reader.

G6-21: "Every row is checked for the keys and types its reader uses (e.g.
``remedied``/``do_not_drive`` booleans, counts ints, ``vin`` strings); a bad row
makes the slice unavailable (route 503, return to service 409), never a 500 or an
empty answer."

Every negative case starts from the REAL writer's output (Athena-style string rows
through ``read_recall_group`` / ``read_warranty_group``, ``slice_cache`` and a JSON
round trip, as ``lifecycle_cache.publish`` stores it) and changes one field. The
positive control proves the checks accept everything the writer produces, so a check
stricter than the writer fails here instead of taking recalls down in staging.
"""
from __future__ import annotations

import copy
import datetime
import json
from unittest.mock import patch

import pytest

import services.fleet_intelligence.recall_source as rs

_NOW = datetime.datetime(2026, 10, 5, 12, 0, 0, tzinfo=datetime.timezone.utc)
_VIN_A = "MRDAZ2024CGA00001"
_VIN_B = "MRDAZ2024CGA00002"
_FLEET_A = "flt-a"
_FLEET_B = "flt-b"
_CAMPAIGN = "MRD-2026-004"
_SNAPSHOT = "2026-10-05"
_ABSENT = object()


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(rs, "_utcnow", lambda: _NOW)


# Athena returns every value as a string (or None for NULL).
_ROWS = {
    "warranty_claims": [
        {"claim_id": "CLM-1", "ro_id": "RO-1", "line_no": "1", "vehicle_vin": _VIN_A,
         "dealer_id": "D-1", "labor_op": "L-1", "fault_code": "P0AB6", "status": "Paid",
         "verdict_status": "approved", "verdict_reason": "within coverage",
         "claimed_amount_usd": "850", "paid_amount_usd": "750.5",
         "paid_at": "2026-01-22", "terms_version": "1"},
        {"claim_id": "CLM-2", "ro_id": "RO-2", "line_no": "1", "vehicle_vin": _VIN_A,
         "dealer_id": "D-1", "labor_op": "L-2", "fault_code": None, "status": "Pending",
         "verdict_status": "requires_review", "verdict_reason": "documents requested",
         "claimed_amount_usd": None, "paid_amount_usd": None,
         "paid_at": None, "terms_version": None},
    ],
    "warranty_candidates": [
        {"ro_id": "RO-3", "line_no": "2", "vehicle_vin": _VIN_A, "dealer_id": "D-1",
         "labor_op": "L-3", "fault_code": None, "coverage_group": "basic",
         "in_service_date": "2024-03-15", "odometer_km": "3200", "repair_date": "2026-09-30",
         "verdict_status": "approved", "verdict_reason": "eligible",
         "matched_rule_id": "R-1", "claimed": "false"},
    ],
    "recall_fleet_summary": [
        {"fleet_id": _FLEET_A, "campaign_id": _CAMPAIGN, "confirmed": "1",
         "population": "2", "remedied": "0", "completion_pct": "0.0"},
        {"fleet_id": _FLEET_B, "campaign_id": _CAMPAIGN, "confirmed": "0",
         "population": "1", "remedied": "1", "completion_pct": None},
    ],
    "recall_vehicle_status": [
        {"campaign_id": _CAMPAIGN, "vin": _VIN_A, "fleet_id": _FLEET_A,
         "match_basis": "CONFIRMED", "confirming_code": "P0AB6",
         "confirming_seen_on": "2026-10-01", "confirming_source": "service_records",
         "remedied": "false", "remedy_ref": None, "remedied_on": None,
         "rule_version": "1", "managed_as_of": _SNAPSHOT},
        {"campaign_id": _CAMPAIGN, "vin": _VIN_B, "fleet_id": _FLEET_B,
         "match_basis": "POPULATION", "confirming_code": None,
         "confirming_seen_on": None, "confirming_source": None,
         "remedied": "true", "remedy_ref": "RO-9", "remedied_on": "2026-09-01",
         "rule_version": "1", "managed_as_of": _SNAPSHOT},
    ],
    "recall_campaigns_received": [
        {"campaign_id": _CAMPAIGN, "manufacturer": "Meridian", "recall_class": "safety",
         "component": "HV battery", "summary": "S.", "consequence": "C.", "remedy": "R.",
         "do_not_drive": "true", "park_outside": "false",
         "remedy_available_from": "2026-09-01", "received_date": "2026-08-15",
         "catalog_version": "3"},
    ],
    "warranty_coverage": [
        {"vin": _VIN_A, "fleet_id": _FLEET_A, "coverage_group": "basic",
         "in_service_date": "2024-03-15", "managed_as_of": _SNAPSHOT,
         "not_in_service": "false", "miles_to_date": "2000", "ends_on": "2028-03-15",
         "miles_limit": "50000", "miles_left": "48000", "daily_avg_miles_30d": "31.5",
         "expires_within_30d": "true"},
        {"vin": _VIN_A, "fleet_id": _FLEET_A, "coverage_group": "powertrain",
         "in_service_date": "2024-03-15", "managed_as_of": _SNAPSHOT,
         "not_in_service": "false", "miles_to_date": None, "ends_on": None,
         "miles_limit": None, "miles_left": None, "daily_avg_miles_30d": None,
         "expires_within_30d": None},
    ],
    "managed_vehicles": [
        {"vin": _VIN_A, "fleet_id": _FLEET_A, "snapshot_date": _SNAPSHOT},
        {"vin": _VIN_B, "fleet_id": _FLEET_B, "snapshot_date": _SNAPSHOT},
    ],
}


def _fake_run_query(sql: str, **_kw):
    # Claims and candidates SQL also name managed_vehicles: match them first.
    for source in ("warranty_claims", "warranty_candidates", "recall_fleet_summary",
                   "recall_vehicle_status", "recall_campaigns_received",
                   "warranty_coverage", "managed_vehicles"):
        if source in sql:
            return copy.deepcopy(_ROWS[source])
    raise AssertionError(f"unexpected query: {sql}")


def _stored(obj):
    """What a reader gets back after lifecycle_cache stores the slice as JSON."""
    return json.loads(json.dumps(obj))


def _groups() -> tuple[dict, dict]:
    kw = dict(workgroup="wg", results_s3_path="s3://bucket/prefix", stage="staging")
    with patch("services.fleet_intelligence.adp_source.run_query", _fake_run_query):
        recall = rs.read_recall_group(object(), **kw)
        warranty = rs.read_warranty_group(object(), **kw)
    return _stored(recall), _stored(warranty)


def _slices(group: dict) -> dict[str, dict]:
    return {name: _stored(body) for name, _scope, body in rs.slice_cache(group)}


def _set(row: dict, key: str, value) -> None:
    if value is _ABSENT:
        row.pop(key, None)
    else:
        row[key] = value


# ---------------------------------------------------------------------------
# Positive control: everything the writer publishes is accepted
# ---------------------------------------------------------------------------

class TestWriterOutputIsAccepted:
    def test_every_recall_slice_loads(self):
        recall, _ = _groups()
        slices = _slices(recall)
        assert len(slices) == 1 + 2 + 16
        rejected = [n for n, b in slices.items() if rs.load_recall_cache(b, kind="recall") is None]
        assert rejected == [], f"writer-produced recall slices rejected: {rejected}"

    def test_every_warranty_slice_loads(self):
        _, warranty = _groups()
        slices = _slices(warranty)
        rejected = [n for n, b in slices.items()
                    if rs.load_recall_cache(b, kind="warranty") is None]
        assert rejected == [], f"writer-produced warranty slices rejected: {rejected}"

    def test_readers_answer_from_writer_output(self):
        recall, warranty = _groups()
        assert rs.get_fleet_summary(None, recall)["available"] is True
        assert rs.get_fleet_summary(_FLEET_A, recall)["available"] is True
        vr = rs.get_vehicle_recalls(_VIN_A, recall)
        assert vr["available"] is True and [c["campaign_id"] for c in vr["campaigns"]] == [_CAMPAIGN]
        assert rs.blocking_recalls(_VIN_A, recall) == [_CAMPAIGN]
        assert rs.blocking_recalls(_VIN_B, recall) == []
        ws = rs.get_warranty_summary(None, warranty, today=_NOW.date())
        assert ws["available"] is True and ws["recovered_ytd_usd"] == 750.5
        assert rs.get_vehicle_coverage(_VIN_A, warranty)["available"] is True
        assert rs.get_warranty_claims(None, warranty)["available"] is True

    def test_nullable_numbers_and_flags_are_accepted(self):
        """paid_amount_usd null or int, expires_within_30d null: still available."""
        _, warranty = _groups()
        warranty["claims"][0]["paid_amount_usd"] = 750
        assert rs.load_recall_cache(warranty, kind="warranty") is not None
        assert warranty["claims"][1]["paid_amount_usd"] is None
        assert warranty["coverage"][1]["expires_within_30d"] is None


# ---------------------------------------------------------------------------
# One field wrong → the slice is unavailable (never a 500, never a wrong 200)
# ---------------------------------------------------------------------------

_RECALL_BAD = [
    ("vehicle_status", "remedied", "false"),
    ("vehicle_status", "remedied", None),
    ("vehicle_status", "remedied", _ABSENT),
    ("vehicle_status", "remedied", 0),
    ("campaigns", "do_not_drive", "false"),
    ("campaigns", "do_not_drive", _ABSENT),
    ("campaigns", "park_outside", "true"),
    ("campaigns", "park_outside", _ABSENT),
    ("fleet_summary", "campaign_id", _ABSENT),
    ("fleet_summary", "campaign_id", 7),
    ("fleet_summary", "confirmed", _ABSENT),
    ("fleet_summary", "population", _ABSENT),
    ("fleet_summary", "remedied", _ABSENT),
    ("fleet_summary", "confirmed", True),
    ("fleet_summary", "population", True),
    ("fleet_summary", "remedied", False),
]

_WARRANTY_BAD = [
    ("claims", "paid_amount_usd", "abc"),
    ("claims", "paid_amount_usd", True),
    ("coverage", "expires_within_30d", "false"),
    ("coverage", "expires_within_30d", 1),
]


def _ids(cases):
    return [f"{lst}.{key}={'<absent>' if v is _ABSENT else repr(v)}" for lst, key, v in cases]


@pytest.mark.parametrize("lst,key,value", _RECALL_BAD, ids=_ids(_RECALL_BAD))
def test_recall_row_with_wrong_type_makes_slice_unavailable(lst, key, value):
    recall, _ = _groups()
    assert rs.load_recall_cache(recall, kind="recall") is not None  # control
    _set(recall[lst][0], key, value)
    assert rs.load_recall_cache(recall, kind="recall") is None, (
        f"recall slice with {lst}[0].{key} wrong must be unavailable"
    )


@pytest.mark.parametrize("lst,key,value", _WARRANTY_BAD, ids=_ids(_WARRANTY_BAD))
def test_warranty_row_with_wrong_type_makes_slice_unavailable(lst, key, value):
    _, warranty = _groups()
    assert rs.load_recall_cache(warranty, kind="warranty") is not None  # control
    _set(warranty[lst][0], key, value)
    assert rs.load_recall_cache(warranty, kind="warranty") is None, (
        f"warranty slice with {lst}[0].{key} wrong must be unavailable"
    )


def test_bad_vehicle_status_row_refuses_return_to_service():
    """blocking_recalls answers None (caller refuses RTS) for a bad remedied value."""
    recall, _ = _groups()
    recall["vehicle_status"][1]["remedied"] = "true"   # VIN_B's only row
    assert rs.blocking_recalls(_VIN_B, recall) is None



# ---------------------------------------------------------------------------
# Loader → route: the three probes from review cycle 3 answer 503, not 500/200
# ---------------------------------------------------------------------------

from services.fleet_intelligence import lifecycle_cache as _lc  # noqa: E402
from services.fleet_intelligence.tests.test_groundings import (  # noqa: E402
    _FLEET_ID as _R_FLEET,
    _VIN as _R_VIN,
    _OPERATOR_CLAIMS,
    _NOW as _R_NOW,
    _event,
    _import_handler,
    _make_table_side_effect,
)
from services.fleet_intelligence.tests.test_recall_routes import (  # noqa: E402
    _rc,
    _wc,
    _set_tables,
    _empty_groundings,
    _veh_table_with_vin,
)


def _get(path: str, *, path_params: dict, query: dict, recall: dict, warranty: dict,
         monkeypatch) -> tuple[int, dict]:
    monkeypatch.setattr(rs, "_utcnow", lambda: _R_NOW)
    _set_tables(monkeypatch)
    handler = _import_handler()
    ev = _event("GET", path, claims=_OPERATOR_CLAIMS, path_params=path_params)
    ev["queryStringParameters"] = query

    def _slice(kind, *, fleet_id=None, vin=None, s3_client=None):
        return copy.deepcopy(warranty if kind == _lc.KIND_WARRANTY else recall)

    with patch.object(handler, "_recall_slice", side_effect=_slice), \
         patch.object(handler, "_table", side_effect=_make_table_side_effect(
             _empty_groundings(), _veh_table_with_vin(_R_FLEET))), \
         patch("services.fleet_intelligence.groundings.open_groundings_for_fleet",
               return_value=[]), \
         patch("services.fleet_intelligence.groundings.open_groundings_for_vehicle",
               return_value=[]):
        r = handler.handler(ev)
    return r["statusCode"], json.loads(r["body"])


class TestBadRowAtTheRoute:
    def test_fleet_summary_row_without_campaign_id_is_503_not_500(self, monkeypatch):
        args = dict(path_params={}, query={"fleetId": _R_FLEET}, warranty=_wc(),
                    monkeypatch=monkeypatch)
        status, body = _get("/api/v1/fleet-intelligence/recalls", recall=_rc(), **args)
        assert status == 200 and body["campaigns"], body          # control
        bad = _rc()
        del bad["fleet_summary"][0]["campaign_id"]
        status, body = _get("/api/v1/fleet-intelligence/recalls", recall=bad, **args)
        assert status == 503, f"got {status}: {body}"
        assert body.get("reason") == "unexpected_shape" and "campaigns" not in body

    def test_claim_with_non_number_paid_amount_is_503_not_500(self, monkeypatch):
        args = dict(path_params={}, query={"fleetId": _R_FLEET}, recall=_rc(),
                    monkeypatch=monkeypatch)
        path = "/api/v1/fleet-intelligence/warranty/summary"
        status, body = _get(path, warranty=_wc(), **args)
        assert status == 200 and body["recovered_ytd_usd"] == 500.0, body   # control
        bad = _wc()
        bad["claims"][0]["paid_amount_usd"] = "abc"
        status, body = _get(path, warranty=bad, **args)
        assert status == 503, f"got {status}: {body}"
        assert body.get("reason") == "unexpected_shape" and "recovered_ytd_usd" not in body

    def test_string_remedied_is_503_not_a_200_passing_the_string(self, monkeypatch):
        args = dict(path_params={"vin": _R_VIN}, query={}, warranty=_wc(),
                    monkeypatch=monkeypatch)
        path = "/api/v1/fleet-intelligence/vehicles/{vin}/recalls"
        status, body = _get(path, recall=_rc(), **args)
        assert status == 200 and body["campaigns"][0]["remedied"] is False, body  # control
        bad = _rc()
        bad["vehicle_status"][0]["remedied"] = "false"
        status, body = _get(path, recall=bad, **args)
        assert status == 503, f"got {status}: {body}"
        assert "campaigns" not in body and "grounding" in body
