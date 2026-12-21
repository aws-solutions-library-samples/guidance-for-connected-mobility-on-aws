"""
Tests for services/owner_visit_history/visit.py.
Covers spec § A: eligibility, render, history_row.
"""
from __future__ import annotations

import json
import pytest

import services.owner_visit_history.visit as visit


# ── Helpers ───────────────────────────────────────────────────────────────────

def mk_ro(lines: list | None = None, **overrides) -> dict:
    base: dict = {
        "customer_type": "retail",
        "initiated_by":  "owner",
        "ro_partition":  "RO",
        "status":        "Delivered",
        "lines":         lines or [],
    }
    base.update(overrides)
    return base


def mk_line(line_no: int = 1, labor_op: str = "ABS-SENSOR-REPLACE-LF",
            pay_type: str = "customer_pay", **overrides) -> dict:
    base: dict = {"line_no": line_no, "labor_op": labor_op, "pay_type": pay_type}
    base.update(overrides)
    return base


_BASE_CHANGED_AT = "2026-11-13T14:30:00.000000+00:00"
_BASE_WRITTEN_AT = "2026-11-13T14:30:01.000000+00:00"


def mk_row(**overrides) -> dict:
    """Call history_row with minimal valid inputs; override any field."""
    defaults = dict(
        vehicle_id="VEH-001",
        changed_at=_BASE_CHANGED_AT,
        vin="1HGCM82633A004352",
        ro_id="RO-001",
        dealer_id="DLR-00001",
        ro_status="Delivered",
        rendered=visit.render(mk_ro([mk_line()]), "Meridian Motors"),
        written_at=_BASE_WRITTEN_AT,
    )
    defaults.update(overrides)
    return visit.history_row(**defaults)


# ── WORK_WORDS: 27 entries, exact keys and capitalised values ─────────────────

_EXPECTED_WORK_WORDS: dict[str, str] = {
    "ABS-SENSOR-REPLACE-LF":        "Left front wheel-speed sensor replacement",
    "ABS-MODULE-REPROGRAM":          "Brake control module update",
    "WIRING-HARNESS-INSPECT":        "Wiring harness inspection",
    "CAT-REPLACE-BANK1":             "Catalytic converter replacement",
    "O2-SENSOR-INSPECT":             "Oxygen sensor inspection",
    "O2-SENSOR-REPLACE-UPSTREAM":    "Oxygen sensor replacement",
    "IGNITION-COIL-REPLACE":         "Ignition coil replacement",
    "SPARK-PLUG-REPLACE":            "Spark plug replacement",
    "FUEL-INJECTOR-SERVICE":         "Fuel injector service",
    "ENGINE-COMPRESSION-TEST":       "Engine compression test",
    "ECM-REPROGRAM":                 "Engine control module update",
    "ECM-REPLACE":                   "Engine control module replacement",
    "CAN-BUS-DIAGNOSE":              "Network wiring diagnosis",
    "MAF-SENSOR-CLEAN":              "Air flow sensor cleaning",
    "VACUUM-LEAK-DIAGNOSE":          "Vacuum leak diagnosis",
    "SRS-MODULE-REPLACE":            "Airbag control module replacement",
    "SRS-MODULE-REPROGRAM":          "Airbag control module update",
    "SRS-WIRING-DIAGNOSE":           "Airbag wiring diagnosis",
    "AIRBAG-CLOCK-SPRING-REPLACE":   "Airbag clock spring replacement",
    "EV-MOTOR-REPLACE":              "Drive motor replacement",
    "EV-BATTERY-REPLACE":            "High-voltage battery replacement",
    "EV-BATTERY-DIAG":               "High-voltage battery diagnosis",
    "BRAKE-PAD-REPLACE":             "Brake pad replacement",
    "BRAKE-ROTOR-REPLACE":           "Brake rotor replacement",
    "TIRE-REPLACE":                  "Tire replacement",
    "COOLANT-FLUSH":                 "Coolant flush",
    "HVAC-COMPRESSOR-REPLACE":       "Air conditioning compressor replacement",
}


def test_work_words_count():
    assert len(visit.WORK_WORDS) == 27


def test_work_words_exact():
    assert visit.WORK_WORDS == _EXPECTED_WORK_WORDS


@pytest.mark.parametrize("op,expected", list(_EXPECTED_WORK_WORDS.items()))
def test_work_words_per_key(op, expected):
    assert visit.WORK_WORDS[op] == expected


# ── eligibility ───────────────────────────────────────────────────────────────

def test_eligible_delivered():
    assert visit.eligibility(mk_ro(), from_status="InProgress", to_status="Delivered") is None


def test_eligible_invoiced():
    assert visit.eligibility(
        mk_ro(status="Invoiced"), from_status="Delivered", to_status="Invoiced"
    ) is None


def test_eligible_ready_to_closed():
    assert visit.eligibility(
        mk_ro(status="Closed"), from_status="Ready", to_status="Closed"
    ) is None


def test_eligible_delivered_to_closed():
    assert visit.eligibility(
        mk_ro(status="Closed"), from_status="Delivered", to_status="Closed"
    ) is None


def test_eligible_invoiced_to_closed():
    assert visit.eligibility(
        mk_ro(status="Closed"), from_status="Invoiced", to_status="Closed"
    ) is None


def test_not_retail():
    ro = mk_ro(customer_type="fleet")
    assert visit.eligibility(ro, from_status="InProgress", to_status="Delivered") == "not_retail"


def test_fleet_booking():
    ro = mk_ro(initiated_by="cms_booking")
    assert visit.eligibility(ro, from_status="InProgress", to_status="Delivered") == "fleet_booking"


def test_not_ro_partition():
    ro = mk_ro(ro_partition="ESTIMATE")
    assert visit.eligibility(ro, from_status="InProgress", to_status="Delivered") == "not_ro_partition"


def test_cancelled():
    ro = mk_ro(cancelled_at="2026-11-10T09:00:00Z")
    assert visit.eligibility(ro, from_status="InProgress", to_status="Delivered") == "cancelled"


def test_not_finished():
    assert visit.eligibility(mk_ro(), from_status="Draft", to_status="InProgress") == "not_finished"


def test_closed_unfinished_draft():
    assert visit.eligibility(
        mk_ro(status="Closed"), from_status="Draft", to_status="Closed"
    ) == "closed_unfinished"


def test_closed_unfinished_inprogress():
    assert visit.eligibility(
        mk_ro(status="Closed"), from_status="InProgress", to_status="Closed"
    ) == "closed_unfinished"


def test_closed_unfinished_awaitingparts():
    assert visit.eligibility(
        mk_ro(status="Closed"), from_status="AwaitingParts", to_status="Closed"
    ) == "closed_unfinished"


def test_status_moved_to_delivered_but_stored_ready():
    ro = mk_ro(status="Ready")
    assert visit.eligibility(ro, from_status="InProgress", to_status="Delivered") == "status_moved"


def test_status_moved_to_delivered_but_stored_inprogress():
    ro = mk_ro(status="InProgress")
    assert visit.eligibility(ro, from_status="InProgress", to_status="Delivered") == "status_moved"


# ── render: work labels ───────────────────────────────────────────────────────

def test_render_work_word_known():
    ro = mk_ro([mk_line(labor_op="ABS-SENSOR-REPLACE-LF")])
    result = visit.render(ro, "Meridian Motors")
    assert result["lines"][0]["work"] == "Left front wheel-speed sensor replacement"


def test_render_fault_code_fallback():
    ro = mk_ro([mk_line(labor_op="UNKNOWN-OP", fault_code="P0301")])
    result = visit.render(ro, "Meridian Motors")
    assert result["lines"][0]["work"] == "Work for fault code P0301"


def test_render_other_work_fallback():
    ro = mk_ro([mk_line(labor_op="UNKNOWN-OP", fault_code="")])
    result = visit.render(ro, "Meridian Motors")
    assert result["lines"][0]["work"] == "Other work"


def test_render_fault_code_lowercase_no_match():
    # lowercase fault code is not a valid DTC → "Other work"
    ro = mk_ro([mk_line(labor_op="UNKNOWN-OP", fault_code="p0301")])
    result = visit.render(ro, "Meridian Motors")
    assert result["lines"][0]["work"] == "Other work"


# ── render: paidBy ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("pay_type,expected_label", [
    ("customer_pay", "Customer pay"),
    ("warranty",     "Warranty"),
    ("recall",       "Recall"),
    ("rsa",          "Roadside assistance"),
    ("internal",     "Paid by the dealer"),
    ("unknown_type", "Ask your dealer"),
])
def test_render_paid_by(pay_type, expected_label):
    ro = mk_ro([mk_line(pay_type=pay_type)])
    result = visit.render(ro, "Meridian Motors")
    assert result["lines"][0]["paidBy"] == expected_label


# ── render: recommended split ─────────────────────────────────────────────────

def test_render_recommended_not_in_done():
    done = mk_line(line_no=1, labor_op="BRAKE-PAD-REPLACE")
    rec  = mk_line(line_no=2, labor_op="TIRE-REPLACE", line_status="recommended")
    dec  = mk_line(line_no=3, labor_op="COOLANT-FLUSH", line_status="declined")
    result = visit.render(mk_ro([done, rec, dec]), "Meridian Motors")
    done_line_nos = {ln["lineNo"] for ln in result["lines"]}
    rec_line_nos  = {ln["lineNo"] for ln in result["recommended"]}
    assert done_line_nos == {1}
    assert rec_line_nos  == {2, 3}


def test_render_recommended_no_paid_by_key():
    rec = mk_line(line_no=1, line_status="recommended")
    result = visit.render(mk_ro([rec]), "Meridian Motors")
    for item in result["recommended"]:
        assert "paidBy" not in item


def test_render_done_lines_have_paid_by():
    ln = mk_line()
    result = visit.render(mk_ro([ln]), "Meridian Motors")
    assert "paidBy" in result["lines"][0]


# ── render: description ───────────────────────────────────────────────────────

def test_render_description_zero_done():
    result = visit.render(mk_ro([]), "Meridian Motors")
    assert result["description"] == "Dealer visit"


def test_render_description_one_done():
    ln = mk_line(labor_op="TIRE-REPLACE")
    result = visit.render(mk_ro([ln]), "Meridian Motors")
    assert result["description"] == "Tire replacement"


def test_render_description_two_done():
    ln1 = mk_line(line_no=1, labor_op="TIRE-REPLACE")
    ln2 = mk_line(line_no=2, labor_op="BRAKE-PAD-REPLACE")
    result = visit.render(mk_ro([ln1, ln2]), "Meridian Motors")
    assert result["description"] == "Tire replacement and 1 more item"


def test_render_description_three_done():
    ln1 = mk_line(line_no=1, labor_op="TIRE-REPLACE")
    ln2 = mk_line(line_no=2, labor_op="BRAKE-PAD-REPLACE")
    ln3 = mk_line(line_no=3, labor_op="COOLANT-FLUSH")
    result = visit.render(mk_ro([ln1, ln2, ln3]), "Meridian Motors")
    assert result["description"] == "Tire replacement and 2 more items"


# ── render: category ─────────────────────────────────────────────────────────

def test_render_category_repair_for_a_repair_op():
    ln = mk_line(labor_op="BRAKE-PAD-REPLACE")  # a repair, not a DMS maintenance op
    result = visit.render(mk_ro([ln]), "Meridian Motors")
    assert result["category"] == "REPAIR"


@pytest.mark.parametrize("op", [
    "BRAKE-INSPECTION", "CABIN-FILTER-REPLACE", "HV-BATTERY-CHECK",
    "OIL-CHANGE", "SCHEDULED-MAINTENANCE", "TIRE-ROTATION",
])
def test_render_category_scheduled_for_each_dms_maintenance_op(op):
    """Each of DMS's six maintenance ops makes a finished visit SCHEDULED, so "service due" moves."""
    ln = mk_line(labor_op=op)
    result = visit.render(mk_ro([ln]), "Meridian Motors")
    assert result["category"] == "SCHEDULED"


def test_render_category_scheduled_with_a_repair_alongside():
    done1 = mk_line(line_no=1, labor_op="BRAKE-PAD-REPLACE")
    done2 = mk_line(line_no=2, labor_op="TIRE-ROTATION")
    result = visit.render(mk_ro([done1, done2]), "Meridian Motors")
    assert result["category"] == "SCHEDULED"


def test_maintenance_ops_pinned():
    """The exact copy of DMS's maintenance ops (labor_operations.json `maintenance: true`)."""
    assert visit.MAINTENANCE_OPS == frozenset({
        "BRAKE-INSPECTION", "CABIN-FILTER-REPLACE", "HV-BATTERY-CHECK",
        "OIL-CHANGE", "SCHEDULED-MAINTENANCE", "TIRE-ROTATION",
    })
    assert isinstance(visit.MAINTENANCE_OPS, frozenset)


def test_render_category_scheduled_when_ops_patched(monkeypatch):
    monkeypatch.setattr(visit, "MAINTENANCE_OPS", frozenset({"OIL-CHANGE"}))
    ln = mk_line(labor_op="OIL-CHANGE")
    result = visit.render(mk_ro([ln]), "Meridian Motors")
    assert result["category"] == "SCHEDULED"


def test_render_category_scheduled_only_for_done_lines(monkeypatch):
    # A maintenance op in a recommended line should NOT make it SCHEDULED
    monkeypatch.setattr(visit, "MAINTENANCE_OPS", frozenset({"OIL-CHANGE"}))
    done = mk_line(line_no=1, labor_op="BRAKE-PAD-REPLACE")
    rec  = mk_line(line_no=2, labor_op="OIL-CHANGE", line_status="recommended")
    result = visit.render(mk_ro([done, rec]), "Meridian Motors")
    assert result["category"] == "REPAIR"


# ── render: warrantyApplied ───────────────────────────────────────────────────

def test_render_warranty_applied_warranty():
    ln = mk_line(pay_type="warranty")
    result = visit.render(mk_ro([ln]), "Meridian Motors")
    assert result["warrantyApplied"] is True


def test_render_warranty_applied_recall():
    ln = mk_line(pay_type="recall")
    result = visit.render(mk_ro([ln]), "Meridian Motors")
    assert result["warrantyApplied"] is True


def test_render_warranty_applied_false():
    ln = mk_line(pay_type="customer_pay")
    result = visit.render(mk_ro([ln]), "Meridian Motors")
    assert result["warrantyApplied"] is False


def test_render_warranty_applied_false_on_recommended_warranty(monkeypatch):
    # warranty on a recommended (not-done) line does NOT set warrantyApplied
    ln = mk_line(line_no=1, pay_type="warranty", line_status="recommended")
    result = visit.render(mk_ro([ln]), "Meridian Motors")
    assert result["warrantyApplied"] is False


# ── render: dealer name ───────────────────────────────────────────────────────

def test_render_dealer_name_valid():
    result = visit.render(mk_ro([mk_line()]), "AutoShop & Sons")
    assert result["provider"] == "AutoShop & Sons"


def test_render_dealer_name_fallback_on_exclamation():
    result = visit.render(mk_ro([mk_line()]), "Bad Name!!!")
    assert result["provider"] == "your Meridian dealer"


def test_render_dealer_name_fallback_on_empty():
    result = visit.render(mk_ro([mk_line()]), "")
    assert result["provider"] == "your Meridian dealer"


def test_render_dealer_name_fallback_on_too_long():
    # max is 1 initial + 59 more = 60 chars; 61 chars must fall back
    name = "A" + "b" * 60
    result = visit.render(mk_ro([mk_line()]), name)
    assert result["provider"] == "your Meridian dealer"


# ── history_row: key set ──────────────────────────────────────────────────────

def test_history_row_exact_keys():
    row = mk_row()
    # Literal 17-key set from spec § A — not derived from visit.HISTORY_ROW_KEYS so a mutant
    # adding a key to both the row and the constant cannot pass undetected (W4).
    assert set(row.keys()) == {
        "vehicleId", "serviceDate", "vin", "serviceId", "status", "category",
        "serviceType", "description", "provider", "providerType", "dealerId",
        "warrantyApplied", "source", "createdVia", "provenance",
        "serviceDetails", "writtenAt",
    }


def test_history_row_no_cost_key():
    row = mk_row()
    assert "cost" not in row


def test_history_row_no_mileage_key():
    row = mk_row()
    assert "mileageAtService" not in row


# ── history_row: serviceDate normalisation ────────────────────────────────────

def test_history_row_service_date_z_suffix():
    row = mk_row(changed_at="2026-11-13T14:30:00.123456Z")
    assert row["serviceDate"] == "2026-11-13T14:30:00.123456+00:00"


def test_history_row_service_date_utc_plus():
    row = mk_row(changed_at="2026-11-13T14:30:00.654321+00:00")
    assert row["serviceDate"] == "2026-11-13T14:30:00.654321+00:00"


def test_history_row_service_date_zero_microseconds():
    # Z with no fractional part → .000000 always present
    row = mk_row(changed_at="2026-11-13T14:30:00Z")
    assert row["serviceDate"] == "2026-11-13T14:30:00.000000+00:00"


# ── history_row: static fields ────────────────────────────────────────────────

def test_history_row_static_fields():
    row = mk_row()
    assert row["status"]        == "COMPLETED"
    assert row["serviceType"]   == "DEALER_VISIT"
    assert row["providerType"]  == "Dealer"
    assert row["source"]        == "dms-repair-order"
    assert row["createdVia"]    == "owner-visit-history"
    assert row["provenance"]    == "dms_repair_order"


def test_history_row_service_details_keys():
    row = mk_row()
    sd = row["serviceDetails"]
    assert set(sd.keys()) == {"lines", "recommended", "roStatus"}


def test_history_row_ro_status_in_service_details():
    row = mk_row(ro_status="Invoiced")
    assert row["serviceDetails"]["roStatus"] == "Invoiced"


# ── history_row: free-text never appears ──────────────────────────────────────

def test_history_row_owner_free_text_never_in_row():
    """The line's free-text 'description' field must never appear anywhere in the row."""
    distinctive = "VERY_DISTINCTIVE_OWNER_CONCERN_XYZ_12345"
    ro = mk_ro([{
        "line_no":    1,
        "labor_op":   "UNKNOWN-OP",   # → "Other work", not the description
        "pay_type":   "customer_pay",
        "description": distinctive,  # free text the owner typed
    }])
    rendered = visit.render(ro, "Meridian Motors")
    row = visit.history_row(
        vehicle_id="VEH-001",
        changed_at=_BASE_CHANGED_AT,
        vin="1HGCM82633A004352",
        ro_id="RO-001",
        dealer_id="DLR-00001",
        ro_status="Delivered",
        rendered=rendered,
        written_at=_BASE_WRITTEN_AT,
    )
    serialised = json.dumps(row)
    assert distinctive not in serialised


def test_render_free_text_not_in_render_output():
    """render() itself must not leak the free-text description."""
    distinctive = "VERY_DISTINCTIVE_OWNER_CONCERN_XYZ_12345"
    ro = mk_ro([{
        "line_no":    1,
        "labor_op":   "UNKNOWN-OP",
        "pay_type":   "customer_pay",
        "description": distinctive,
    }])
    result = visit.render(ro, "Meridian Motors")
    assert distinctive not in json.dumps(result)


# ── Stored-value hardening (architect, 2026-11-13) ───────────────────────────
from decimal import Decimal as _D


def test_render_none_and_decimal_values_from_dynamodb():
    """DynamoDB gives Decimal line numbers, and a stored line can carry None for op or code."""
    ro = {"lines": [
        {"line_no": _D(2), "labor_op": None, "fault_code": None, "pay_type": "customer_pay"},
        {"line_no": _D(1), "labor_op": "TIRE-REPLACE", "pay_type": "warranty"},
        {"labor_op": "COOLANT-FLUSH", "pay_type": "internal"},
        "not a line",
    ]}
    out = visit.render(ro, None)
    assert out["lines"] == [
        {"lineNo": 1, "work": "Tire replacement", "paidBy": "Warranty"},
        {"lineNo": 2, "work": "Other work", "paidBy": "Customer pay"},
        {"lineNo": None, "work": "Coolant flush", "paidBy": "Paid by the dealer"},
    ]
    assert all(type(i["lineNo"]) in (int, type(None)) for i in out["lines"])
    assert out["provider"] == "your Meridian dealer"
    assert out["description"] == "Tire replacement and 2 more items"


def test_render_lines_none_is_dealer_visit():
    out = visit.render({"lines": None}, "Meridian of Portland")
    assert out["lines"] == [] and out["description"] == "Dealer visit"
    assert out["provider"] == "Meridian of Portland"


# ── Review cycle 2 suggestions (architect): N8-N12 ───────────────────────────


def test_regexes_reject_trailing_newline():
    out = visit.render({"lines": [{"line_no": 1, "labor_op": "", "fault_code": "C0035\n",
                                   "pay_type": "customer_pay"}]}, "Meridian of Portland\n")
    assert out["provider"] == "your Meridian dealer"
    assert out["lines"][0]["work"] == "Other work"


def test_normalise_dt_converts_offsets_to_utc():
    assert visit._normalise_dt("2026-11-13T10:00:00+05:00") == "2026-11-13T05:00:00.000000+00:00"
    assert visit._normalise_dt("2026-11-13T10:00:00Z") == "2026-11-13T10:00:00.000000+00:00"


def test_unhashable_line_values_do_not_raise():
    ro = {"lines": [{"line_no": 1, "labor_op": ["X"], "line_status": ["recommended"],
                     "fault_code": {"a": 1}, "pay_type": "customer_pay"}]}
    out = visit.render(ro, "Meridian of Portland")
    assert out["lines"] == [{"lineNo": 1, "work": "Other work", "paidBy": "Customer pay"}]
    assert out["category"] == "REPAIR"


def test_unhashable_pay_type_does_not_raise():
    out = visit.render({"lines": [{"line_no": 1, "labor_op": "", "pay_type": ["warranty"]},
                                  {"line_no": 2, "labor_op": "", "pay_type": {"a": 1}}]}, "Meridian of Portland")
    assert [i["paidBy"] for i in out["lines"]] == ["Ask your dealer", "Ask your dealer"]
    assert out["warrantyApplied"] is False
