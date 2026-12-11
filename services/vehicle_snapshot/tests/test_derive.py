"""
Red-phase tests for services/vehicle_snapshot/derive.py — task 1.2.
(Updated per review.md Cycle 1: C1, C2, W1, W2, "1.2 fixtures" suggestions.)

Interface pinned here (task 4.1 must honour it):

    latest_energy_row(rows: list[dict]) -> dict | None
        # Returns the row with the latest usage_date; None if rows is empty.
        # Picks by usage_date, NOT by battery_age_days.

    derive_odometer(
        start_mi: float | None,
        daily_usage: list[dict],              # rows: 'usage_date' (str ISO-8601), 'miles_driven' (float)
        in_service_date: str | None = None,   # if set, rows before this date are excluded
    ) -> {'value': float | None, 'asOf': str | None, 'basis': str}

    derive_battery_age(
        in_service_date: str,      # ISO-8601 date
        energy_row: dict | None,   # row: 'usage_date' (str)
    ) -> {'value': int | None, 'asOf': str | None, 'basis': str}
        # value = (usage_date − in_service_date).days  (calendar)
        # Day-0 convention: age is 0 on the in-service day itself (matches ADP 1.5).

    derive_battery_health(
        energy_row: dict | None,   # row: 'state_of_health_pct' (float), 'usage_date' (str)
    ) -> {'value': float | None, 'asOf': str | None, 'basis': str}

    derive_battery_charge(
        energy_row: dict | None,   # row: 'end_soc_pct' (float), 'usage_date' (str)
    ) -> {'value': float | None, 'asOf': str | None, 'basis': str}

    derive_service(
        pm_rows: list[dict] | None,              # None = read failed → open null; [] = 0
        avx_action_items: list[dict] | None,     # None = read failed → open null; [] = 0
        service_records: list[dict] | None,      # None = read failed → completed null
        dms_repair_orders: list[dict] | None,    # None = read failed → completed null
        cms_service_history: list[dict] | None,  # None = read failed → completed null
    ) -> {'open': int | None, 'openAsOf': str | None,
          'completed': int | None, 'completedAsOf': str | None, 'basis': str}
        # open       = count of pm_rows where status in ('overdue', 'due')
        #            + count of avx_action_items where
        #                action_kind in ('book_fleet_service', 'book_recall_service')
        #                AND status in ('pending', 'approved', 'auto_approved', 'blocked', 'stalled')
        #              (D2: open = not yet resolved; terminal statuses not open;
        #               unknown → open count null — decision 2026-10-22 ~17:40Z)
        # openAsOf   = data_as_of from pm_rows  (spec D2: pm_vehicle_status.data_as_of)
        # completed  = count of closed service records across three sources:
        #              service_records (all rows; dated by service_date)
        #              + dms_repair_orders where closed_at is NOT None (dated by closed_at)
        #                (F3.8: open DMS ROs where closed_at is None do NOT count)
        #              + cms_service_history (all rows; dated by serviceDate)
        # completedAsOf = latest date across:
        #                 service_records[*].service_date,
        #                 dms_repair_orders[*].closed_at (only for rows with closed_at set),
        #                 cms_service_history[*].serviceDate
        # None pm_rows or None avx_action_items → open null     (spec § D6 failed-read rule)
        # None service_records                  → completed null (spec § D6 failed-read rule)
        # None dms_repair_orders                → completed null (F3.8: any failed source → null)
        # None cms_service_history              → completed null (F3.8: any failed source → null)

    derive_faults(
        fault_rows: list[dict] | None,        # None = read failed → null; [] = empty read → 0
    ) -> {'open': int | None, 'history': int | None, 'asOf': str | None, 'basis': str}
        # open    = distinct codes whose status is exactly 'open' (the view's rule)
        # history = distinct codes
        # None inputs (failed reads) produce null; [] produces 0 (spec § D6).

All derivations:
  - Return null (None) with asOf: None when their required input is None (read failed).
  - An empty list [] means a successful read with zero results; counts return 0 not null.
  - Never substitute 0 or 100 for a missing value (spec § D2, decision 3).
  - A real 0 in the data survives as 0, not null.
  - basis is always 'history' for history-only derivations (spec § D2).

Fault rows use the ADP vehicle_fault_status_daily column contract (the daily copy of
the vehicle_fault_status view FI reads; fleet_fault_events/interface.md § 4):
  one row per (vin, code); 'code' (str), 'status' ('open' | 'cleared'),
  'last_seen' (ISO-8601 DATE str). A qualifying DMS repair dated on or after the
  latest sighting makes status 'cleared' even while an occurrence is uncleared
  (ADP G6-D1; user's answer on 5.2 C1, 2026-10-24).

Fixtures sourced from spec research (derivations.md):
  - Car (a) MRDAZ01S0SC02GPD4, 2026-10-16: four CMS trips totalling 81.37 km = 50.56 mi.
    CMS trip distance is in km; ADP daily_usage.miles_driven is in miles.
    The two agree: 81.37 km / 1.60934 ≈ 50.56 mi (one-source rule, spec checked-not-a-defect).

All tests are marked xfail(strict=True, raises=(ImportError, AttributeError)):
  - they must fail until task 4.1 delivers derive.py;
  - will become a hard error if derive.py lands without satisfying them;
  - raises= ensures "fails only because the module/attribute is absent" (review suggestion).
"""
import pytest

# ---------------------------------------------------------------------------
# Fixture literals — real column names from the spec and research
# ---------------------------------------------------------------------------

# Car (a) 2026-10-16: ADP daily_usage row (miles)
_DAILY_2026_10_16 = {"usage_date": "2026-10-16", "miles_driven": 50.56}
# Corresponding four CMS trips totalled 81.37 km; 81.37 / 1.60934 = 50.56 mi.
_CMS_TRIPS_2026_10_16_KM = 81.37
_KM_PER_MI = 1.60934

# Car (a) in-service date (purchaseDate from the spec inventory)
_IN_SERVICE_DATE = "2025-03-10"

# Two consecutive energy_usage rows for battery-age growth tests.
# IMPORTANT (C1): battery_age_days is set to values that DIFFER from the calendar
# date difference (2500 ≠ 589, 7 ≠ 590).  A derive.py that returns
# energy_row["battery_age_days"] will fail the age assertions, which is the
# C1 mutation.  derive.py must compute (usage_date − in_service_date).days.
_ENERGY_ROW_DAY1 = {
    "usage_date": "2026-10-20",
    "state_of_health_pct": 95.1,
    "end_soc_pct": 82.3,
    "battery_age_days": 2500,   # field present in ADP rows; derive.py MUST ignore it
}
_ENERGY_ROW_DAY2 = {
    "usage_date": "2026-10-21",
    "state_of_health_pct": 95.0,
    "end_soc_pct": 77.8,
    "battery_age_days": 7,      # field present in ADP rows; derive.py MUST ignore it
}

# PM rows matching adp_staging_fleet_health.pm_vehicle_status schema
_PM_OVERDUE = {
    "task_code": "BRAKE_INSPECTION",
    "status": "overdue",
    "data_as_of": "2026-10-21",
}
_PM_DUE = {
    "task_code": "CABIN_FILTER",
    "status": "due",
    "data_as_of": "2026-10-21",
}
_PM_CURRENT = {
    "task_code": "TIRE_ROTATION",
    "status": "current",
    "data_as_of": "2026-10-21",
}

# Service records (adp_staging_service_records.service_records schema)
_SERVICE_RECORD_1 = {"service_date": "2026-09-10", "service_type": "OIL_CHANGE"}
_SERVICE_RECORD_2 = {"service_date": "2026-07-04", "service_type": "TIRE_ROTATION"}

# Fault rows — ADP vehicle_fault_status_daily column contract (one row per vin, code;
# status 'open' | 'cleared' by the view's rule; last_seen is a DATE string).
_FAULT_OPEN = {
    "code": "P0420",
    "status": "open",
    "last_seen": "2026-10-15",    # DATE
}
_FAULT_CLEARED = {
    "code": "P0300",
    "status": "cleared",
    "last_seen": "2026-09-01",    # DATE
}
# A code with an uncleared occurrence and a qualifying DMS repair dated on or after its
# latest sighting: the view says 'cleared' (G6-D1), so the snapshot must not count it open.
_FAULT_REPAIRED_UNCLEARED = {
    "code": "C0035",
    "status": "cleared",
    "last_seen": "2026-10-18",
    "repair_ref": "RO-1001",
}

# ---------------------------------------------------------------------------
# AVX action queue items (D2 "open service items from the AVX action queue")
# action_kind values from fi_action_queue.NEVER_AUTO_APPROVED (:163-166):
#   'book_fleet_service' = stage D service item
#   'book_recall_service' = stage C recall booking
# Open statuses (decision 2026-10-22 ~17:40Z): pending, approved, auto_approved, blocked, stalled.
# Terminal (not open): executed, rejected, expired, refused, failed, overridden, cancelled.
# 'unknown' → open count null ("Couldn't load"), never treated as 0.
# 'acknowledge_only' is not a service booking kind and must never count.
# ---------------------------------------------------------------------------

_AVX_BOOK_FLEET_PENDING = {
    "action_kind": "book_fleet_service",    # stage D (fi_action_queue.py:165)
    "status": "pending",
}
_AVX_BOOK_RECALL_PENDING = {
    "action_kind": "book_recall_service",   # stage C (fi_action_queue.py:163)
    "status": "pending",
}
_AVX_BOOK_FLEET_EXECUTED = {
    "action_kind": "book_fleet_service",
    "status": "executed",   # resolved — not open
}
_AVX_ACKNOWLEDGE_PENDING = {
    "action_kind": "acknowledge_only",      # not a service booking kind
    "status": "pending",
}
_AVX_BOOK_FLEET_APPROVED = {
    "action_kind": "book_fleet_service",
    "status": "approved",       # open (approved, not yet executed) — decision 2026-10-22 ~17:40Z
}
_AVX_BOOK_FLEET_REJECTED = {
    "action_kind": "book_fleet_service",
    "status": "rejected",       # terminal — not open
}
_AVX_BOOK_FLEET_UNKNOWN = {
    "action_kind": "book_fleet_service",
    "status": "unknown",        # triggers null open count — decision 2026-10-22 ~17:40Z
}

# DMS repair orders — date fields: opened_at (when RO was created), closed_at (when closed)
# F3.8: only CLOSED DMS ROs count as completed service, dated by closed_at.
# Schema source: DMS dms_storage_stack.py:113-114; vin-opened-index sort key is opened_at.
_DMS_RO_CLOSED_1 = {"ro_id": "RO-DLRTEST-202610-0001", "opened_at": "2026-10-15", "closed_at": "2026-10-17"}
_DMS_RO_CLOSED_2 = {"ro_id": "RO-DLRTEST-202609-0001", "opened_at": "2026-09-20", "closed_at": "2026-09-25"}
_DMS_RO_OPEN_1   = {"ro_id": "RO-DLRTEST-202610-0002", "opened_at": "2026-10-16", "closed_at": None}

# CMS service history — date field: serviceDate
# (storage_stack.py:87; DynamoDB sort key of service_history table)
_CMS_SVC_1 = {"serviceId": "svc-cms-001", "serviceDate": "2026-10-05"}

# Two energy rows where the highest battery_age_days is NOT the latest usage_date.
# Used by W1 tests to verify latest_energy_row picks by usage_date only.
# Picking by battery_age_days would select _ENERGY_ROW_OLD_HIGH_AGE (battery_age_days=2000,
# usage_date=2026-10-18) instead of the correct row (battery_age_days=589,
# usage_date=2026-10-20).
_ENERGY_ROW_OLD_HIGH_AGE = {
    "usage_date": "2026-10-18",
    "state_of_health_pct": 90.0,
    "end_soc_pct": 50.0,
    "battery_age_days": 2000,   # highest battery_age_days but NOT the latest usage_date
}
_ENERGY_ROW_LATEST_DATE = {
    "usage_date": "2026-10-20",
    "state_of_health_pct": 95.1,
    "end_soc_pct": 82.3,
    "battery_age_days": 589,    # lower battery_age_days but IS the latest usage_date
}


# ---------------------------------------------------------------------------
# Lazy import helper — fails at call time (not collection time)
# ---------------------------------------------------------------------------

def _import_derive():
    from services.vehicle_snapshot import derive as _m  # noqa: PLC0415
    return _m


# ---------------------------------------------------------------------------
# latest_energy_row selector (W1: battery row must come from latest usage_date)
# ---------------------------------------------------------------------------

def test_latest_energy_row_picks_by_usage_date():
    """latest_energy_row returns the row with the latest usage_date, ignoring battery_age_days.

    W1: The AVX defect was picking by battery_age_days (adp_battery_source.py:281-291).
    This fixture has the highest battery_age_days on an OLDER usage_date, so the
    mutant (pick by battery_age_days) returns the wrong row and this test fails.
    """
    d = _import_derive()
    # _ENERGY_ROW_OLD_HIGH_AGE: usage_date=2026-10-18, battery_age_days=2000
    # _ENERGY_ROW_LATEST_DATE:  usage_date=2026-10-20, battery_age_days=589
    result = d.latest_energy_row([_ENERGY_ROW_OLD_HIGH_AGE, _ENERGY_ROW_LATEST_DATE])
    # Must return the 2026-10-20 row, NOT the one with the higher battery_age_days (2000)
    assert result is not None
    assert result["usage_date"] == "2026-10-20"
    assert result["state_of_health_pct"] == pytest.approx(95.1)


def test_latest_energy_row_none_on_empty():
    """latest_energy_row returns None for an empty list."""
    d = _import_derive()
    assert d.latest_energy_row([]) is None


# ---------------------------------------------------------------------------
# Odometer
# ---------------------------------------------------------------------------

def test_odometer_sums_daily_miles():
    """odometer = start_mi + Σ daily_usage.miles_driven over all rows."""
    d = _import_derive()
    result = d.derive_odometer(
        start_mi=21000.0,
        daily_usage=[
            {"usage_date": "2026-10-14", "miles_driven": 39.97},
            {"usage_date": "2026-10-15", "miles_driven": 46.88},
            _DAILY_2026_10_16,
        ],
    )
    assert result["value"] == pytest.approx(21000.0 + 39.97 + 46.88 + 50.56, abs=0.01)   # F3.8: was rel=1e-4
    assert result["asOf"] == "2026-10-16"
    assert result["basis"] == "history"


def test_odometer_covered_day_uses_adp_daily_miles():
    """On a covered day derive_odometer uses the ADP daily_usage figure (in miles).

    Renamed from test_odometer_covered_day_matches_cms_trips (F3.8 Cycle 2 suggestion 1):
    derive.py never sees the raw CMS trips (km); ADP already agrees (81.37 km / 1.60934 ≈ 50.56 mi).
    That agreement is a data-layer invariant checked in research/build-facts.md, not in this unit test.
    This test pins that derive_odometer adds the daily_usage figure to the start odometer.

    W2 fix: tolerance is abs=0.01 (≈0.01 mi), not rel=1e-4 (≈2 mi on 20k start).
    """
    d = _import_derive()
    start_mi = 20000.0
    result = d.derive_odometer(start_mi=start_mi, daily_usage=[_DAILY_2026_10_16])
    # Delta must equal the ADP miles (= CMS trips in km / km_per_mi)
    expected_delta = _CMS_TRIPS_2026_10_16_KM / _KM_PER_MI
    assert result["value"] == pytest.approx(start_mi + expected_delta, abs=0.01)   # W2: was rel=1e-4


def test_odometer_null_when_start_missing():
    """null + asOf null when start_mi is None."""
    d = _import_derive()
    result = d.derive_odometer(start_mi=None, daily_usage=[_DAILY_2026_10_16])
    assert result["value"] is None
    assert result["asOf"] is None


def test_odometer_zero_start_survives():
    """start_mi=0 with real rows → value=Σmiles (a real 0 is not null)."""
    d = _import_derive()
    result = d.derive_odometer(start_mi=0.0, daily_usage=[_DAILY_2026_10_16])
    assert result["value"] is not None
    assert result["value"] == pytest.approx(50.56, rel=1e-4)


def test_odometer_empty_daily_usage_without_isd_asof_none():
    """Empty daily_usage without in_service_date: asOf is None (no date available).

    F3.8 Cycle 2 suggestion 3: split into two cases.
    When no usage rows and no in_service_date, there is no 'as of' anchor.
    """
    d = _import_derive()
    result = d.derive_odometer(start_mi=20000.0, daily_usage=[])
    assert result["value"] == pytest.approx(20000.0, abs=0.01)
    assert result["asOf"] is None


def test_odometer_empty_daily_usage_with_isd_asof_is_isd():
    """Empty daily_usage + in_service_date: asOf = in_service_date.

    F3.8 Cycle 2 suggestion 3: when no usage rows but in_service_date is known,
    the start odometer dates to the in-service day (the derivation's earliest anchor).

    Mutation: return asOf=None regardless of in_service_date → fails (expects ISD).
    """
    d = _import_derive()
    result = d.derive_odometer(start_mi=20000.0, daily_usage=[], in_service_date=_IN_SERVICE_DATE)
    assert result["value"] == pytest.approx(20000.0, abs=0.01)
    assert result["asOf"] == _IN_SERVICE_DATE   # in_service_date when daily_usage is empty


def test_odometer_excludes_rows_before_in_service_date():
    """Rows with usage_date before in_service_date are excluded from the sum (spec § D2).

    Suggestion: test summing only from in-service to as-of.
    """
    d = _import_derive()
    result = d.derive_odometer(
        start_mi=20000.0,
        daily_usage=[
            {"usage_date": "2024-06-01", "miles_driven": 999.0},  # before ISD — must be excluded
            _DAILY_2026_10_16,                                      # after ISD — included
        ],
        in_service_date=_IN_SERVICE_DATE,
    )
    assert result["value"] == pytest.approx(20000.0 + 50.56, abs=0.01)
    assert result["asOf"] == "2026-10-16"


# ---------------------------------------------------------------------------
# Battery age
# C1: day-0 convention; fixture battery_age_days intentionally ≠ date difference
# ---------------------------------------------------------------------------

def test_battery_age_zero_on_in_service_day():
    """Age is 0 on the in-service day itself (day-0 convention, matches ADP 1.5).

    C1 / day-0 convention: (in_service_date − in_service_date).days = 0.
    battery_age_days=500 in the fixture so reading the column fails.
    """
    d = _import_derive()
    row = {
        "usage_date": _IN_SERVICE_DATE,
        "state_of_health_pct": 100.0,
        "end_soc_pct": 100.0,
        "battery_age_days": 500,   # must be ignored; correct answer is 0
    }
    result = d.derive_battery_age(_IN_SERVICE_DATE, row)
    assert result["value"] == 0
    assert result["asOf"] == _IN_SERVICE_DATE


def test_battery_age_grows_one_per_day():
    """Age on day+1 is exactly one calendar day more than on day.

    Works regardless of battery_age_days values in the fixture (2500 and 7),
    because derive must compute from date strings.
    """
    d = _import_derive()
    age_day1 = d.derive_battery_age(_IN_SERVICE_DATE, _ENERGY_ROW_DAY1)
    age_day2 = d.derive_battery_age(_IN_SERVICE_DATE, _ENERGY_ROW_DAY2)
    assert age_day1["value"] is not None
    assert age_day2["value"] is not None
    assert age_day2["value"] - age_day1["value"] == 1


def test_battery_age_correct_calendar_days():
    """2025-03-10 → 2026-10-20 = 589 calendar days (day-0 on in-service day).

    C1 fix: was 590 (off-by-one; review showed 589 is the correct calendar diff).
    _ENERGY_ROW_DAY1.battery_age_days = 2500 ≠ 589, so reading the field fails.
    """
    d = _import_derive()
    result = d.derive_battery_age(_IN_SERVICE_DATE, _ENERGY_ROW_DAY1)
    assert result["value"] == 589      # C1: was 590
    assert result["asOf"] == "2026-10-20"
    assert result["basis"] == "history"   # suggestion: add basis to age result


def test_battery_age_null_when_no_energy_row():
    """null with asOf null when energy_row is None."""
    d = _import_derive()
    result = d.derive_battery_age(_IN_SERVICE_DATE, None)
    assert result["value"] is None
    assert result["asOf"] is None


# ---------------------------------------------------------------------------
# Battery health
# W1: health must come from latest usage_date, not highest battery_age_days
# ---------------------------------------------------------------------------

def test_battery_health_from_energy_row():
    """state_of_health_pct and usage_date flow through unchanged."""
    d = _import_derive()
    result = d.derive_battery_health(_ENERGY_ROW_DAY1)
    assert result["value"] == pytest.approx(95.1)
    assert result["asOf"] == "2026-10-20"
    assert result["basis"] == "history"   # suggestion: add basis


def test_battery_health_null_when_no_row():
    """null + asOf null when energy_row is None."""
    d = _import_derive()
    result = d.derive_battery_health(None)
    assert result["value"] is None
    assert result["asOf"] is None


def test_battery_health_uses_latest_usage_date_row():
    """Health comes from the row selected by latest_energy_row (latest usage_date).

    W1: The row with battery_age_days=2000 has usage_date=2026-10-18; the row
    with battery_age_days=589 has usage_date=2026-10-20.  Picking by battery_age_days
    would give soh=90.0 from the older row.  Picking by latest usage_date gives 95.1.
    """
    d = _import_derive()
    row = d.latest_energy_row([_ENERGY_ROW_OLD_HIGH_AGE, _ENERGY_ROW_LATEST_DATE])
    result = d.derive_battery_health(row)
    assert result["value"] == pytest.approx(95.1)   # from _ENERGY_ROW_LATEST_DATE
    assert result["asOf"] == "2026-10-20"


# ---------------------------------------------------------------------------
# Battery charge
# W1: charge must come from latest usage_date, not highest battery_age_days
# ---------------------------------------------------------------------------

def test_battery_charge_from_end_soc():
    """end_soc_pct and usage_date flow through unchanged."""
    d = _import_derive()
    result = d.derive_battery_charge(_ENERGY_ROW_DAY1)
    assert result["value"] == pytest.approx(82.3)
    assert result["asOf"] == "2026-10-20"
    assert result["basis"] == "history"   # suggestion: add basis


def test_battery_charge_null_when_no_row():
    """null + asOf null when energy_row is None."""
    d = _import_derive()
    result = d.derive_battery_charge(None)
    assert result["value"] is None
    assert result["asOf"] is None


def test_battery_charge_zero_survives():
    """end_soc_pct=0 is a real reading; must not become null."""
    d = _import_derive()
    row = {"usage_date": "2026-10-10", "end_soc_pct": 0.0, "state_of_health_pct": 94.5,
           "battery_age_days": 580}
    result = d.derive_battery_charge(row)
    assert result["value"] == pytest.approx(0.0)
    assert result["value"] is not None


def test_battery_charge_uses_latest_usage_date_row():
    """Charge comes from the row selected by latest_energy_row (latest usage_date).

    W1: The row with battery_age_days=2000 has end_soc_pct=50.0 (usage_date=2026-10-18).
    The row with battery_age_days=589 has end_soc_pct=82.3 (usage_date=2026-10-20).
    Picking by battery_age_days gives the wrong 50.0.
    """
    d = _import_derive()
    row = d.latest_energy_row([_ENERGY_ROW_OLD_HIGH_AGE, _ENERGY_ROW_LATEST_DATE])
    result = d.derive_battery_charge(row)
    assert result["value"] == pytest.approx(82.3)   # from _ENERGY_ROW_LATEST_DATE
    assert result["asOf"] == "2026-10-20"


# ---------------------------------------------------------------------------
# Service
# C2: None (read failed) → null; [] (empty successful read) → 0
# Positive control: real 0 open survives (not coerced to null)
# ---------------------------------------------------------------------------

def test_service_open_counts_overdue_and_due():
    """open = count of PM rows with status 'overdue' or 'due'; 'current' excluded."""
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[_PM_OVERDUE, _PM_DUE, _PM_CURRENT],
        avx_action_items=[],
        service_records=[_SERVICE_RECORD_1],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["open"] == 2


def test_service_completed_from_service_records():
    """completed = len(service_records); completedAsOf = latest service_date."""
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[_PM_CURRENT],
        avx_action_items=[],
        service_records=[_SERVICE_RECORD_1, _SERVICE_RECORD_2],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["completed"] == 2
    assert result["completedAsOf"] == "2026-09-10"


def test_service_null_when_inputs_are_none():
    """null open, null completed, null asOf when all required inputs are None (read failed, spec § D6).

    C2 fix: was pm_rows=[], service_records=[] (empty list gave null, wrong per D6).
    Null means the read failed; the screen says 'Couldn't load'.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=None,
        avx_action_items=None,
        service_records=None,
        dms_repair_orders=None,
        cms_service_history=None,
    )
    assert result["open"] is None
    assert result["completed"] is None
    assert result["openAsOf"] is None
    assert result["completedAsOf"] is None


def test_service_zero_on_empty_successful_read():
    """open=0 and completed=0 when both lists are empty (successful read with 0 results).

    C2 positive control: D6 says 0 faults from a successful read shows as 0.
    An empty list [] is a successful read, not a failed read.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["open"] == 0
    assert result["completed"] == 0


def test_service_zero_open_when_all_pm_current():
    """open=0 when pm_rows has rows but none are overdue/due (real 0 survives, not null).

    C2 positive control: pm_rows=[_PM_CURRENT] → open should be 0, not null.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[_PM_CURRENT],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["open"] == 0
    assert result["open"] is not None


def test_service_basis_is_history():
    """basis is 'history' for all service derivations (spec § D2)."""
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[_PM_OVERDUE],
        avx_action_items=[],
        service_records=[_SERVICE_RECORD_1],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["basis"] == "history"


# ---------------------------------------------------------------------------
# Service — W1 new inputs: avx_action_items, dms_repair_orders, cms_service_history
# Separate asOf per part: openAsOf (from PM), completedAsOf (latest across sources)
# ---------------------------------------------------------------------------

def test_service_open_includes_avx_pending_service_actions():
    """open counts pending book_fleet_service (stage D) and book_recall_service (stage C) items.

    D2: 'open service items on the car in the AVX action queue (stage D service items,
    stage C recall bookings)'. action_kind values from fi_action_queue.NEVER_AUTO_APPROVED
    (:163-166). Only status='pending' counts; 'executed' does not.

    Mutation: ignore avx_action_items → open=0 not 2; this test fails.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[_AVX_BOOK_FLEET_PENDING, _AVX_BOOK_RECALL_PENDING],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["open"] == 2     # both pending service-booking items
    assert result["open"] is not None


def test_service_open_excludes_non_pending_and_non_service_kinds():
    """Executed service items and non-booking kinds don't count as open.

    Mutation 1: count avx items regardless of status → _AVX_BOOK_FLEET_EXECUTED gives open=1.
    Mutation 2: count all action kinds → _AVX_ACKNOWLEDGE_PENDING gives open=1.
    Both mutations produce open != 0; this test fails.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[_AVX_BOOK_FLEET_EXECUTED, _AVX_ACKNOWLEDGE_PENDING],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["open"] == 0   # executed + wrong kind: both excluded


def test_service_open_counts_non_pending_open_status():
    """An approved item counts as open — not just pending.

    Decision 2026-10-22 ~17:40Z: open = pending | approved | auto_approved | blocked | stalled.
    A 'pending only' implementation returns 0; this assertion fails on that mutation.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[_AVX_BOOK_FLEET_APPROVED],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["open"] == 1     # approved is open; 'pending only' impl returns 0


def test_service_open_excludes_terminal_status():
    """A terminal status (rejected) does not count as open.

    Decision 2026-10-22 ~17:40Z: rejected is terminal — not open.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[_AVX_BOOK_FLEET_REJECTED],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["open"] == 0     # rejected is terminal


def test_service_open_null_when_avx_item_has_unknown_status():
    """unknown status on an AVX item → open count null, never 0.

    Decision 2026-10-22 ~17:40Z: unknown counts as a failed read for that item;
    the whole open count becomes null ("Couldn't load").
    An impl treating unknown as 0 returns 0; this assertion fails on that mutation.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[_AVX_BOOK_FLEET_UNKNOWN],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["open"] is None     # unknown → null, never 0


def test_service_completed_includes_closed_dms_repair_orders():
    """completed includes closed DMS repair orders only (closed_at is not None).

    F3.8: DMS ROs are 'completed service' only when closed. An open RO (closed_at=None)
    is still in progress and does not count.
    dms_repair_orders rows use closed_at as the completion date (not opened_at).

    Mutation: ignore closed_at filter, count ALL dms_repair_orders → closed+open=2 not 1.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[_DMS_RO_CLOSED_1],   # has closed_at → counts
        cms_service_history=[],
    )
    assert result["completed"] == 1
    assert result["completed"] is not None


def test_service_open_dms_ro_not_counted_as_completed():
    """An open DMS RO (closed_at=None) does NOT count as completed service.

    F3.8: open_at is present but closed_at is None → RO is still in progress.
    Mutation: count ALL dms_repair_orders → open RO counted, completed=1 not 0.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[_DMS_RO_OPEN_1],     # closed_at=None → does NOT count
        cms_service_history=[],
    )
    assert result["completed"] == 0


def test_service_completed_includes_cms_service_history():
    """completed includes CMS service history (spec D2: 'plus CMS service history').

    cms_service_history rows use serviceDate (storage_stack.py:87; sort key).

    Mutation: ignore cms_service_history → completed=0 not 1; this test fails.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],          # ADP source: empty
        dms_repair_orders=[],        # no DMS ROs
        cms_service_history=[_CMS_SVC_1],
    )
    assert result["completed"] == 1
    assert result["completed"] is not None


def test_service_null_when_dms_ros_none():
    """completed is null when dms_repair_orders is None (failed read of a completed source).

    F3.8: None from ANY completed source → completed null (D6 failed-read rule extends
    to all three completed sources, not just service_records).

    Mutation: treat None dms_repair_orders as [] → completed=0 not null; fails.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[_PM_CURRENT],
        avx_action_items=[],
        service_records=[],          # empty (successful read)
        dms_repair_orders=None,      # FAILED read → completed null
        cms_service_history=[],
    )
    assert result["completed"] is None
    assert result["completedAsOf"] is None


def test_service_null_when_cms_history_none():
    """completed is null when cms_service_history is None (failed read of a completed source).

    F3.8: same rule — any completed-source None → completed null.

    Mutation: treat None cms_service_history as [] → completed=0 not null; fails.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[_PM_CURRENT],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=None,    # FAILED read → completed null
    )
    assert result["completed"] is None
    assert result["completedAsOf"] is None
    """open is null when avx_action_items is None, even if pm_rows has items.

    D6: a failed read ('Couldn't load') gives null, not 0.  If the action queue
    read fails, we cannot accurately report the full open count (spec D2 requires
    both PM and AVX queue items for the open count).

    Mutation: treat None avx_action_items as 0 → open=1 (from PM), not null; fails.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[_PM_OVERDUE],
        avx_action_items=None,       # AVX queue read failed
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["open"] is None


def test_service_open_as_of_from_pm_data_as_of():
    """openAsOf comes from pm_rows[*].data_as_of, not from the service record dates.

    W1 fix: the old single 'asOf' mixed PM data_as_of with the latest service date.
    D2 specifies openAsOf = pm_vehicle_status.data_as_of.

    Mutation: use service_record date for openAsOf → '2026-09-10' not '2026-10-21'; fails.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[_PM_OVERDUE],          # data_as_of = '2026-10-21'
        avx_action_items=[],
        service_records=[_SERVICE_RECORD_1],   # service_date = '2026-09-10'
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["openAsOf"] == "2026-10-21"   # from PM, not from service records
    assert result["openAsOf"] != "2026-09-10"   # must differ from service date


def test_service_completed_as_of_uses_closed_at_across_sources():
    """completedAsOf = latest date across service_records, closed dms_repair_orders, cms_service_history.

    F3.8: DMS ROs use closed_at, not opened_at. Fixture dates:
    - service_records[0].service_date = '2026-09-10'
    - _DMS_RO_CLOSED_1.closed_at = '2026-10-17' (latest)   ← opened_at was '2026-10-15'
    - _CMS_SVC_1.serviceDate = '2026-10-05'

    completedAsOf must be '2026-10-17' (from closed_at), not '2026-10-15' (opened_at).

    Mutation: use opened_at instead of closed_at → '2026-10-15' not '2026-10-17'; fails.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[_PM_CURRENT],
        avx_action_items=[],
        service_records=[_SERVICE_RECORD_1],   # service_date = '2026-09-10'
        dms_repair_orders=[_DMS_RO_CLOSED_1],  # closed_at = '2026-10-17' (latest)
        cms_service_history=[_CMS_SVC_1],      # serviceDate = '2026-10-05'
    )
    assert result["completedAsOf"] == "2026-10-17"   # closed_at, not opened_at
    assert result["completed"] == 3   # 1 ADP + 1 closed DMS + 1 CMS


# ---------------------------------------------------------------------------
# Faults
# C2: None (read failed) → null; [] (empty successful read) → 0
# Rows: vehicle_fault_status_daily (one per vin, code), counted per code
# ---------------------------------------------------------------------------

def test_faults_split_open_and_history():
    """open = codes whose status is 'open'; history = codes the car has had.

    The repaired-but-uncleared code reads 'cleared' in the view (G6-D1), so it counts
    in history and not in open. asOf is the latest last_seen, whichever code it is on.
    """
    d = _import_derive()
    result = d.derive_faults([_FAULT_OPEN, _FAULT_CLEARED, _FAULT_REPAIRED_UNCLEARED])
    assert result["open"] == 1
    assert result["history"] == 3
    assert result["asOf"] == "2026-10-18"   # latest last_seen (the repaired code's)


def test_faults_open_is_only_status_open():
    """A status other than exactly 'open' is not open (FI counts status == 'open')."""
    d = _import_derive()
    rows = [{"code": "P0420", "status": "OPEN", "last_seen": "2026-10-15"},
            {"code": "P0300", "status": None, "last_seen": "2026-10-14"},
            {"code": "P0171", "status": "open", "last_seen": "2026-10-13"}]
    result = d.derive_faults(rows)
    assert result["open"] == 1
    assert result["history"] == 3


def test_faults_count_each_code_once():
    """Two rows of one code count once. The job's reader fails a read holding a
    duplicate (vin, code), as FI's does; derive folds them only as a defence."""
    d = _import_derive()
    rows = [_FAULT_OPEN, dict(_FAULT_OPEN), _FAULT_CLEARED]
    result = d.derive_faults(rows)
    assert result["open"] == 1
    assert result["history"] == 2


def test_faults_asof_ignores_missing_last_seen():
    """A row without last_seen doesn't break asOf; all missing → asOf None."""
    d = _import_derive()
    assert d.derive_faults([{"code": "P0420", "status": "open", "last_seen": None},
                            _FAULT_CLEARED])["asOf"] == "2026-09-01"
    only_missing = d.derive_faults([{"code": "P0420", "status": "open", "last_seen": None}])
    assert only_missing["open"] == 1
    assert only_missing["asOf"] is None


def test_faults_null_when_input_is_none():
    """null open, null history, null asOf when fault_rows is None (read failed, spec § D6).

    C2 fix: was fault_rows=[] (empty list gave null, wrong per D6).
    Null means the read failed; the screen says 'Couldn't load'.
    """
    d = _import_derive()
    result = d.derive_faults(None)
    assert result["open"] is None
    assert result["history"] is None
    assert result["asOf"] is None


def test_faults_zero_on_empty_successful_read():
    """open=0 and history=0 when fault_rows=[] (successful read with 0 results).

    C2 positive control: D6 says 0 faults from a successful read shows as 0.
    """
    d = _import_derive()
    result = d.derive_faults([])
    assert result["open"] == 0
    assert result["history"] == 0


def test_faults_basis_is_history():
    """basis is 'history' for all fault derivations (spec § D2)."""
    d = _import_derive()
    result = d.derive_faults([_FAULT_OPEN])
    assert result["basis"] == "history"


# ── Fix Group 24: openItems, openItemsTotal, recent (F24.1) ──────────────────

# PM rows with the NEW columns the updated SQL will return (next_due_date,
# next_due_miles, last_done_date).  snapshot_date / row_count / copy_rows kept
# so these fixtures also work in job integration tests.
_PM_OVERDUE_FG24 = {
    "vin": "MRDN001", "task_code": "OIL_CHANGE", "status": "overdue",
    "data_as_of": "2026-10-25", "snapshot_date": "2026-10-25",
    "row_count": 3, "copy_rows": 3,
    "next_due_date": "2026-10-01", "next_due_miles": 24000,
    "last_done_date": "2026-04-01",
}
_PM_DUE_FG24 = {
    "vin": "MRDN001", "task_code": "TIRE_ROTATION", "status": "due",
    "data_as_of": "2026-10-25", "snapshot_date": "2026-10-25",
    "row_count": 3, "copy_rows": 3,
    "next_due_date": "2026-11-15", "next_due_miles": 25000,
    "last_done_date": "2026-05-15",
}
_PM_DUE_EARLIER_FG24 = {
    "vin": "MRDN001", "task_code": "BRAKE_FLUSH", "status": "due",
    "data_as_of": "2026-10-25", "snapshot_date": "2026-10-25",
    "row_count": 3, "copy_rows": 3,
    "next_due_date": "2026-11-01", "next_due_miles": None,
    "last_done_date": None,
}
_PM_OVERDUE_LATER_FG24 = {
    "vin": "MRDN001", "task_code": "AIR_FILTER", "status": "overdue",
    "data_as_of": "2026-10-25", "snapshot_date": "2026-10-25",
    "row_count": 3, "copy_rows": 3,
    "next_due_date": "2026-10-10",  # later than OIL_CHANGE 10-01
    "next_due_miles": None, "last_done_date": None,
}

# Service records with per-record detail (post-conversion format).
# per_vin_count is the total count from the window function, not capped at 10.
_SVC_REC_FG24_1 = {
    "vin": "MRDN001", "service_id": "SVC-001",
    "service_date": "2026-09-10", "service_type": "OIL_CHANGE",
    "outcome": "PASS", "parts_used": ["oil_filter", "oil_5w30"],
    "dtc_codes": None, "per_vin_count": 3,
}
_SVC_REC_FG24_2 = {
    "vin": "MRDN001", "service_id": "SVC-002",
    "service_date": "2026-07-04", "service_type": "TIRE_ROTATION",
    "outcome": None, "parts_used": None,
    "dtc_codes": ["P0001"], "per_vin_count": 3,
}
_SVC_REC_FG24_3 = {
    "vin": "MRDN001", "service_id": "SVC-003",
    "service_date": "2026-05-20", "service_type": "BRAKE_INSPECT",
    "outcome": "WARN", "parts_used": None,
    "dtc_codes": None, "per_vin_count": 3,
}

# DMS RO and CMS history fixtures (unchanged structure)
_DMS_RO_FG24 = {
    "ro_id": "RO-001", "vehicle_vin": "MRDN001",
    "status": "Delivered", "closed_at": "2026-10-01",
}
_CMS_SVC_FG24 = {
    "vehicleId": "VEH-1", "serviceDate": "2026-10-05",
    "status": "COMPLETED", "category": "REPAIR",
}

# FI queue item (open booking)
_FI_BOOKING_FG24 = {
    "vin": "MRDN001", "action_kind": "book_fleet_service", "status": "pending",
}


def _derive_fg24_baseline():
    """Call derive_service with the F24 fixtures; return the result."""
    d = _import_derive()
    return d.derive_service(
        pm_rows=[_PM_OVERDUE_FG24, _PM_DUE_FG24],
        avx_action_items=[_FI_BOOKING_FG24],
        service_records=[_SVC_REC_FG24_1, _SVC_REC_FG24_2, _SVC_REC_FG24_3],
        dms_repair_orders=[_DMS_RO_FG24],
        cms_service_history=[_CMS_SVC_FG24],
    )


# ── FG24-D1: openItems present in output ─────────────────────────────────────

def test_fg24_openItems_present():
    """derive_service must include openItems in its output (FG24 contract)."""
    result = _derive_fg24_baseline()
    assert "openItems" in result, "derive_service must return openItems key"


def test_fg24_openItemsTotal_present():
    """derive_service must include openItemsTotal in its output."""
    result = _derive_fg24_baseline()
    assert "openItemsTotal" in result, "derive_service must return openItemsTotal key"


def test_fg24_recent_present():
    """derive_service must include recent in its output."""
    result = _derive_fg24_baseline()
    assert "recent" in result, "derive_service must return recent key"


# ── FG24-D2: openItems content and order ─────────────────────────────────────

def test_fg24_openItems_pm_overdue_item_fields():
    """openItem for a PM overdue row has correct keys and values.

    Mutation: remove dueDate → test fails (key required by contract).
    """
    result = _derive_fg24_baseline()
    items = result["openItems"]
    assert items is not None
    overdue = [i for i in items if i.get("status") == "overdue"]
    assert overdue, "At least one overdue item expected"
    item = overdue[0]
    assert item["source"] == "maintenance_plan"
    assert item["task"] == "OIL_CHANGE"
    assert item["dueDate"] == "2026-10-01"
    assert item["dueMiles"] == 24000
    assert item["lastDone"] == "2026-04-01"


def test_fg24_openItems_order_overdue_before_due():
    """Overdue PM items precede due PM items (contract order).

    Mutation: sort all items by dueDate only (drop status grouping) → first item
    would be the overdue item with earliest date, but group order breaks when
    a due item has an earlier dueDate than the overdue items — not tested here
    since overdue here is earlier. Use separate group-break test instead.
    """
    d = _import_derive()
    # overdue item has dueDate 2026-10-10; due item has 2026-11-01
    # Without group ordering, both would sort correctly by date alone.
    # Force a counterexample: overdue with LATER date than a due item.
    result = d.derive_service(
        pm_rows=[
            _PM_OVERDUE_LATER_FG24,  # overdue, dueDate 2026-10-10
            _PM_DUE_EARLIER_FG24,    # due, dueDate 2026-11-01
        ],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    items = result["openItems"]
    assert items is not None and len(items) == 2
    assert items[0]["status"] == "overdue", (
        "overdue must come before due regardless of dueDate — "
        f"got first item status={items[0]['status']!r}"
    )
    assert items[1]["status"] == "due"


def test_fg24_openItems_fi_queue_after_pm():
    """FI queue items come after all PM items (contract order).

    Mutation: sort FI items with PM items by dueDate → FI item with null dueDate
    could be placed first (null sorts differently across implementations).
    """
    result = _derive_fg24_baseline()
    items = result["openItems"]
    assert items is not None
    sources = [i["source"] for i in items]
    # All maintenance_plan entries must appear before any fi_queue entry
    plan_positions = [i for i, s in enumerate(sources) if s == "maintenance_plan"]
    fi_positions = [i for i, s in enumerate(sources) if s == "fi_queue"]
    assert fi_positions, "Expected at least one fi_queue item"
    assert plan_positions, "Expected at least one maintenance_plan item"
    assert max(plan_positions) < min(fi_positions), (
        "All maintenance_plan items must precede all fi_queue items; "
        f"order={sources}"
    )


def test_fg24_openItems_within_overdue_sorted_by_due_date():
    """Within the overdue group, items are sorted by dueDate ascending.

    Mutation: drop sort within group → items appear in fixture order (OIL_CHANGE
    overdue 10-01 before AIR_FILTER overdue 10-10 — same as sorted, but reverse
    fixture insertion catches the mutation).
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[
            _PM_OVERDUE_LATER_FG24,   # overdue, dueDate 2026-10-10
            _PM_OVERDUE_FG24,         # overdue, dueDate 2026-10-01 — earlier
        ],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    items = result["openItems"]
    assert items is not None and len(items) == 2
    assert items[0]["dueDate"] == "2026-10-01", (
        f"Earlier dueDate must come first; got {items[0]['dueDate']!r}"
    )
    assert items[1]["dueDate"] == "2026-10-10"


def test_fg24_openItems_fi_item_keys():
    """FI queue item has correct keys and source.

    Mutation: set source='maintenance_plan' for fi_queue items → test fails.
    """
    result = _derive_fg24_baseline()
    fi_items = [i for i in result["openItems"] if i.get("source") == "fi_queue"]
    assert fi_items, "Expected at least one fi_queue item"
    item = fi_items[0]
    assert item["source"] == "fi_queue"
    # decisions ~22:25Z: task is label, not raw action_kind
    assert item["task"] == "Fleet service booking", (
        f"FI task must be label 'Fleet service booking'; got {item['task']!r}"
    )
    assert item["status"] == "pending"
    assert item["dueDate"] is None
    assert item["dueMiles"] is None
    assert item["lastDone"] is None


def test_fg24_openItems_cap_at_10():
    """openItems list is capped at 10 items.

    Mutation: remove cap → 12-item list passes key-set but breaks cap test.
    """
    d = _import_derive()
    many_pm = [
        {
            "vin": "X", "task_code": f"TASK_{i}", "status": "overdue",
            "data_as_of": "2026-10-25", "snapshot_date": "2026-10-25",
            "row_count": 12, "copy_rows": 12,
            "next_due_date": f"2026-10-{i:02d}", "next_due_miles": None,
            "last_done_date": None,
        }
        for i in range(1, 13)   # 12 overdue PM rows
    ]
    result = d.derive_service(
        pm_rows=many_pm,
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["openItems"] is not None
    assert len(result["openItems"]) == 10, (
        f"openItems must be capped at 10; got {len(result['openItems'])}"
    )


def test_fg24_openItemsTotal_equals_open_count():
    """openItemsTotal == open count (the untruncated count).

    Mutation: set openItemsTotal = len(openItems) → fails when open > 10.
    """
    d = _import_derive()
    many_pm = [
        {
            "vin": "X", "task_code": f"TASK_{i}", "status": "overdue",
            "data_as_of": "2026-10-25", "snapshot_date": "2026-10-25",
            "row_count": 12, "copy_rows": 12,
            "next_due_date": f"2026-10-{i:02d}", "next_due_miles": None,
            "last_done_date": None,
        }
        for i in range(1, 13)
    ]
    result = d.derive_service(
        pm_rows=many_pm,
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["openItemsTotal"] == result["open"] == 12, (
        "openItemsTotal must equal open count (12), not len(openItems) (10)"
    )


def test_fg24_openItems_null_when_open_null():
    """openItems is null exactly when open is null (failed read).

    Mutation: return [] instead of null → key is not null, breaks contract.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=None,  # failed read → open is null
        avx_action_items=None,
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["open"] is None
    assert result["openItems"] is None, (
        f"openItems must be null when open is null; got {result['openItems']!r}"
    )
    assert result["openItemsTotal"] is None, (
        f"openItemsTotal must be null when open is null; got {result['openItemsTotal']!r}"
    )


def test_fg24_openItems_empty_list_when_open_zero():
    """openItems is [] (empty list) when open count is 0 (successful read, nothing open)."""
    d = _import_derive()
    # No overdue/due pm rows, no open avx items
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["open"] == 0
    assert result["openItems"] == [], (
        f"openItems must be [] when open=0; got {result['openItems']!r}"
    )
    assert result["openItemsTotal"] == 0


# ── FG24-D3: recent content ───────────────────────────────────────────────────

def test_fg24_recent_from_service_records():
    """recent includes items from ADP service_records with correct fields.

    Mutation: drop service_records from recent build → test fails.
    """
    result = _derive_fg24_baseline()
    assert result["recent"] is not None
    svc_items = [i for i in result["recent"] if i.get("source") == "service_record"]
    assert svc_items, "Expected at least one service_record in recent"
    item = svc_items[0]
    assert item["source"] == "service_record"
    assert item["date"] == "2026-09-10"
    assert item["type"] == "OIL_CHANGE"
    assert item["outcome"] == "PASS"
    assert item["parts"] == ["oil_filter", "oil_5w30"]
    assert item["codes"] is None
    assert item["id"] == "SVC-001"


def test_fg24_recent_from_dms_ros():
    """recent includes items from DMS closed repair orders.

    Mutation: exclude DMS from recent → test fails.
    """
    result = _derive_fg24_baseline()
    dms_items = [i for i in result["recent"] if i.get("source") == "dealer_repair_order"]
    assert dms_items, "Expected at least one dealer_repair_order in recent"
    item = dms_items[0]
    assert item["source"] == "dealer_repair_order"
    assert item["date"] == "2026-10-01"
    # decisions ~22:25Z: type = null, outcome = RO status
    assert item["type"] is None, (
        f"DMS type must be null (decisions ~22:25Z); got {item['type']!r}"
    )
    assert item["outcome"] == "Delivered", (
        f"DMS outcome must equal RO status 'Delivered'; got {item['outcome']!r}"
    )
    assert item["parts"] is None
    assert item["codes"] is None
    assert item["id"] == "RO-001"


def test_fg24_recent_from_cms_service_history():
    """recent includes items from CMS service history with category as type.

    Mutation: exclude CMS from recent → test fails.
    """
    result = _derive_fg24_baseline()
    cms_items = [i for i in result["recent"] if i.get("source") == "cms_service"]
    assert cms_items, "Expected at least one cms_service in recent"
    item = cms_items[0]
    assert item["source"] == "cms_service"
    assert item["date"] == "2026-10-05"
    assert item["type"] == "REPAIR"  # from category field
    assert item["outcome"] is None
    assert item["parts"] is None
    assert item["codes"] is None
    # id is null for CMS (no service-level PK)
    assert item["id"] is None


def test_fg24_recent_null_when_completed_null():
    """recent is null exactly when completed is null.

    Mutation: return [] instead of null → breaks the null contract.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=None,  # failed read → completed null
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["completed"] is None
    assert result["recent"] is None, (
        f"recent must be null when completed is null; got {result['recent']!r}"
    )


def test_fg24_recent_newest_first():
    """recent items are sorted newest first.

    Mutation: sort ascending → test fails when the newest item appears last.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[_SVC_REC_FG24_1, _SVC_REC_FG24_2, _SVC_REC_FG24_3],
        dms_repair_orders=[_DMS_RO_FG24],
        cms_service_history=[_CMS_SVC_FG24],
    )
    items = result["recent"]
    assert items is not None and len(items) >= 2
    dates = [i["date"] for i in items if i.get("date")]
    for i in range(len(dates) - 1):
        assert dates[i] >= dates[i + 1], (
            f"recent must be sorted newest-first; dates={dates}"
        )


def test_fg24_recent_cap_at_10():
    """recent is capped at 10 items.

    Mutation: remove cap → 11-item list breaks pagination contract.
    """
    d = _import_derive()
    many_svc = [
        {"vin": "X", "service_id": f"SVC-{i:03d}",
         "service_date": f"2026-{10 - i // 3:02d}-{i % 28 + 1:02d}",
         "service_type": "OIL_CHANGE", "outcome": "PASS",
         "parts_used": None, "dtc_codes": None,
         "per_vin_count": 11}
        for i in range(11)
    ]
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=many_svc,
        dms_repair_orders=[],
        cms_service_history=[],
    )
    assert result["recent"] is not None
    assert len(result["recent"]) == 10, (
        f"recent must be capped at 10; got {len(result['recent'])}"
    )


# ── FG24-D4: key set pins (set-equality mutation guards) ─────────────────────

_EXPECTED_SERVICE_BLOCK_KEYS = frozenset({
    "open", "openAsOf", "openItems", "openItemsTotal",
    "completed", "completedAsOf", "recent", "basis",
})
_EXPECTED_OPEN_ITEM_KEYS = frozenset({
    "source", "task", "status", "dueDate", "dueMiles", "lastDone",
})
_EXPECTED_RECENT_ITEM_KEYS = frozenset({
    "source", "date", "type", "outcome", "parts", "codes", "id",
})


def test_fg24_service_block_key_set():
    """service block has exactly the contracted keys — no more, no less.

    Positive control: derive_service output must match _EXPECTED_SERVICE_BLOCK_KEYS.
    Mutation: add total_cost_usd → set mismatch → test fails.
    """
    result = _derive_fg24_baseline()
    assert set(result.keys()) == _EXPECTED_SERVICE_BLOCK_KEYS, (
        f"service block keys mismatch: got {set(result.keys())!r}, "
        f"expected {_EXPECTED_SERVICE_BLOCK_KEYS!r}"
    )


def test_fg24_open_item_key_set():
    """Each openItem has exactly the contracted keys — no more, no less.

    Mutation: add total_cost_usd to an openItem → set mismatch → test fails.
    """
    result = _derive_fg24_baseline()
    items = result.get("openItems") or []
    for item in items:
        assert set(item.keys()) == _EXPECTED_OPEN_ITEM_KEYS, (
            f"openItem key set mismatch: got {set(item.keys())!r}, "
            f"expected {_EXPECTED_OPEN_ITEM_KEYS!r}"
        )


def test_fg24_recent_item_key_set():
    """Each recent item has exactly the contracted keys — no more, no less.

    Mutation: add customer_id to a recent item → set mismatch → test fails.
    """
    result = _derive_fg24_baseline()
    items = result.get("recent") or []
    for item in items:
        assert set(item.keys()) == _EXPECTED_RECENT_ITEM_KEYS, (
            f"recent item key set mismatch: got {set(item.keys())!r}, "
            f"expected {_EXPECTED_RECENT_ITEM_KEYS!r}"
        )


def test_fg24_counts_unchanged_with_per_vin_count():
    """completed uses per_vin_count when present, not len(service_records).

    With 3 ADP service records (per_vin_count=3) + 1 DMS RO + 1 CMS →
    completed must be 5, not 3+1+1=5. Same result here; the mutation is:
    use per_vin_count=10 (different from len=3) → completed should be 12.

    Mutation: use len(service_records) instead of per_vin_count → test fails
    when per_vin_count differs from len (i.e. when capped at 10).
    """
    d = _import_derive()
    # 3 records returned but per_vin_count says 10 total
    svc_with_big_count = [
        {**_SVC_REC_FG24_1, "per_vin_count": 10},
        {**_SVC_REC_FG24_2, "per_vin_count": 10},
        {**_SVC_REC_FG24_3, "per_vin_count": 10},
    ]
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=svc_with_big_count,
        dms_repair_orders=[_DMS_RO_FG24],
        cms_service_history=[_CMS_SVC_FG24],
    )
    # 10 (per_vin_count) + 1 DMS + 1 CMS = 12
    assert result["completed"] == 12, (
        f"completed must use per_vin_count=10; got {result['completed']}. "
        "Mutation check: using len=3 would give 5."
    )


# ── Fix Group 24 cycle 2 — red tests added before fixes ──────────────────────

# ── W2: FI task label ─────────────────────────────────────────────────────────

def test_fg24_fi_task_is_label_not_raw_kind():
    """W2: FI queue items must use a human-readable label for task, not the raw action_kind.

    Decisions ~22:25Z: book_fleet_service → 'Fleet service booking',
    book_recall_service → 'Recall service booking'.

    Mutation: use raw action_kind → 'book_fleet_service' appears in the UI column.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[{"vin": "X", "action_kind": "book_fleet_service", "status": "pending"}],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    items = result["openItems"] or []
    fi = [i for i in items if i["source"] == "fi_queue"]
    assert fi, "Expected at least one fi_queue item"
    assert fi[0]["task"] == "Fleet service booking", (
        f"FI task must be label 'Fleet service booking', not raw kind; got {fi[0]['task']!r}"
    )


def test_fg24_fi_recall_task_label():
    """W2: book_recall_service maps to 'Recall service booking'.

    Mutation: use raw kind → 'book_recall_service' leaks to UI.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[{"vin": "X", "action_kind": "book_recall_service", "status": "approved"}],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    items = result["openItems"] or []
    fi = [i for i in items if i["source"] == "fi_queue"]
    assert fi, "Expected at least one fi_queue item"
    assert fi[0]["task"] == "Recall service booking", (
        f"FI recall task must be label 'Recall service booking'; got {fi[0]['task']!r}"
    )


# ── DMS type/outcome (decisions ~22:25Z) ──────────────────────────────────────

def test_fg24_dms_recent_type_is_null():
    """DMS repair order in recent: type must be null (decisions ~22:25Z).

    Mutation: set type = status → 'Delivered' leaks into the Type column.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[_DMS_RO_FG24],
        cms_service_history=[],
    )
    dms_items = [i for i in (result["recent"] or []) if i["source"] == "dealer_repair_order"]
    assert dms_items, "Expected a DMS recent item"
    assert dms_items[0]["type"] is None, (
        f"DMS recent type must be null; got {dms_items[0]['type']!r}"
    )


def test_fg24_dms_recent_outcome_is_status():
    """DMS repair order in recent: outcome = RO status (decisions ~22:25Z).

    The source label already says 'Dealer repair order'; outcome surfaces status.
    Mutation: leave outcome null → Outcome column is blank for all DMS rows.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[_DMS_RO_FG24],  # status = "Delivered"
        cms_service_history=[],
    )
    dms_items = [i for i in (result["recent"] or []) if i["source"] == "dealer_repair_order"]
    assert dms_items, "Expected a DMS recent item"
    assert dms_items[0]["outcome"] == "Delivered", (
        f"DMS recent outcome must equal RO status; got {dms_items[0]['outcome']!r}"
    )


# ── S3: CMS category '' → None ────────────────────────────────────────────────

def test_fg24_cms_empty_category_type_is_none():
    """S3: CMS row with category='' yields type=None, not ''.

    An empty string slips past the '?? \'—\'' null-coalescing guard in the UI.
    Mutation: pass category through verbatim → type='' renders as an empty cell.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[{
            "vehicleId": "VEH-1", "serviceDate": "2026-10-10",
            "status": "COMPLETED", "category": "",
        }],
    )
    cms_items = [i for i in (result["recent"] or []) if i["source"] == "cms_service"]
    assert cms_items, "Expected a CMS recent item"
    assert cms_items[0]["type"] is None, (
        f"CMS type must be None when category=''; got {cms_items[0]['type']!r}"
    )


# ── S3: CMS no-serviceDate excluded from recent (still counted in completed) ──

def test_fg24_cms_no_service_date_excluded_from_recent():
    """S3: CMS row without serviceDate is excluded from recent (date is non-null by contract).

    Mutation: include the row → recent has an item with date=None.
    """
    d = _import_derive()
    cms_rows = [
        {"vehicleId": "VEH-1", "serviceDate": "2026-09-01", "status": "COMPLETED",
         "category": "REPAIR"},   # has date → in recent
        {"vehicleId": "VEH-1", "serviceDate": None, "status": "COMPLETED",
         "category": "OIL"},     # no date → excluded from recent
    ]
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=cms_rows,
    )
    recent = result["recent"] or []
    cms_items = [i for i in recent if i["source"] == "cms_service"]
    assert len(cms_items) == 1, (
        f"Only 1 CMS row with serviceDate should appear in recent; got {len(cms_items)}"
    )
    assert cms_items[0]["date"] == "2026-09-01"


def test_fg24_cms_no_service_date_still_counted_in_completed():
    """S3: CMS row without serviceDate still counts in completed (only excluded from recent).

    Mutation: drop it from completed too → completed undercounts.
    """
    d = _import_derive()
    cms_rows = [
        {"vehicleId": "VEH-1", "serviceDate": "2026-09-01", "status": "COMPLETED",
         "category": "REPAIR"},
        {"vehicleId": "VEH-1", "serviceDate": None, "status": "COMPLETED",
         "category": "OIL"},
    ]
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=cms_rows,
    )
    # 2 CMS rows (with and without serviceDate) both count toward completed
    assert result["completed"] == 2, (
        f"Both CMS rows must count in completed regardless of serviceDate; "
        f"got {result['completed']}"
    )


# ── S4: secondary sort by task within openItems groups ────────────────────────

def test_fg24_openItems_same_due_date_sorted_by_task():
    """S4: within a due-date group, items with equal dueDate sort by task ascending.

    Mutation: stable sort only by dueDate → order is input-dependent.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[
            {
                "vin": "X", "task_code": "TIRE_ROTATION", "status": "overdue",
                "data_as_of": "2026-10-25", "snapshot_date": "2026-10-25",
                "row_count": 2, "copy_rows": 2,
                "next_due_date": "2026-10-01",
                "next_due_miles": None, "last_done_date": None,
            },
            {
                "vin": "X", "task_code": "AIR_FILTER", "status": "overdue",
                "data_as_of": "2026-10-25", "snapshot_date": "2026-10-25",
                "row_count": 2, "copy_rows": 2,
                "next_due_date": "2026-10-01",  # same dueDate — tie broken by task
                "next_due_miles": None, "last_done_date": None,
            },
        ],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    items = result["openItems"] or []
    assert len(items) == 2
    assert items[0]["task"] == "AIR_FILTER", (
        f"Same-dueDate overdue items sorted by task asc; AIR_FILTER before TIRE_ROTATION; "
        f"got tasks={[i['task'] for i in items]}"
    )
    assert items[1]["task"] == "TIRE_ROTATION"


def test_fg24_due_group_sorted_by_date_then_task():
    """Review cycle 2 W7: the `due` group is sorted by due date ascending, ties by task.

    Rows arrive in reverse date order, with two rows tied on the earliest date and
    given in reverse task order. Mutation D-a (drop the `_due.sort`) leaves input order.
    """
    d = _import_derive()

    def _due_row(task, due_date):
        return {
            "vin": "X", "task_code": task, "status": "due",
            "data_as_of": "2026-10-25", "snapshot_date": "2026-10-25",
            "row_count": 3, "copy_rows": 3,
            "next_due_date": due_date, "next_due_miles": None, "last_done_date": None,
        }

    result = d.derive_service(
        pm_rows=[
            _due_row("WIPER_BLADES", "2026-12-15"),
            _due_row("TIRE_ROTATION", "2026-11-02"),
            _due_row("CABIN_FILTER", "2026-11-02"),
        ],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    items = result["openItems"] or []
    assert [(i["task"], i["dueDate"]) for i in items] == [
        ("CABIN_FILTER", "2026-11-02"),
        ("TIRE_ROTATION", "2026-11-02"),
        ("WIPER_BLADES", "2026-12-15"),
    ]
    assert all(i["status"] == "due" for i in items)


def test_fg24_openItems_lists_exactly_the_items_open_counts():
    """Review cycle 3 W2: openItems holds the same items that `open` counts, and no others.

    Inputs mix the three counted rows (one overdue and one due plan task, one pending
    fleet booking) with rows every filter must drop: plan tasks in ADP's other two
    statuses (`current`, `no_history`, pm_vehicle_status.sql), executed and rejected
    bookings, and a pending non-booking action (`acknowledge_only`).
    Mutations caught: D-z (plan status filter removed), D-i (FI status filter removed
    from the list), D-y (FI action_kind filter removed from the list).
    """
    d = _import_derive()

    def _plan_row(task, status, due_date):
        return {
            "vin": "X", "task_code": task, "status": status,
            "data_as_of": "2026-10-25", "snapshot_date": "2026-10-25",
            "row_count": 4, "copy_rows": 4,
            "next_due_date": due_date, "next_due_miles": None, "last_done_date": None,
        }

    result = d.derive_service(
        pm_rows=[
            _plan_row("TIRE_ROTATION", "current", "2027-01-10"),
            _plan_row("OIL_CHANGE", "overdue", "2026-10-01"),
            _plan_row("BRAKE_FLUSH", "no_history", None),
            _plan_row("CABIN_FILTER", "due", "2026-11-15"),
        ],
        avx_action_items=[
            {"action_kind": "book_fleet_service", "status": "executed"},
            {"action_kind": "acknowledge_only", "status": "pending"},
            {"action_kind": "book_fleet_service", "status": "pending"},
            {"action_kind": "book_recall_service", "status": "rejected"},
        ],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    items = result["openItems"]
    assert [(i["source"], i["task"], i["status"]) for i in items] == [
        ("maintenance_plan", "OIL_CHANGE", "overdue"),
        ("maintenance_plan", "CABIN_FILTER", "due"),
        ("fi_queue", "Fleet service booking", "pending"),
    ]
    assert len(items) == result["openItemsTotal"] == result["open"] == 3


def test_fg24_fi_items_sorted_by_task():
    """S4: FI items (all null dueDate) sort by task ascending.

    Mutation: FI items in input order → order indeterminate across runs.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[
            {"vin": "X", "action_kind": "book_recall_service", "status": "pending"},
            {"vin": "X", "action_kind": "book_fleet_service", "status": "approved"},
        ],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    items = result["openItems"] or []
    fi = [i for i in items if i["source"] == "fi_queue"]
    assert len(fi) == 2
    # "Fleet service booking" < "Recall service booking" alphabetically
    assert fi[0]["task"] == "Fleet service booking", (
        f"FI items sorted by label asc; Fleet service booking first; "
        f"got tasks={[i['task'] for i in fi]}"
    )
    assert fi[1]["task"] == "Recall service booking"


# ── W7: recent tie order and CMS projection ────────────────────────────────────

def test_fg24_recent_same_date_tie_by_id_descending():
    """W7: recent items with the same date are ordered by id descending.

    Mutation: sort ties by id ascending → order reverses for same-date items.
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[
            {"vin": "X", "service_id": "SVC-001", "service_date": "2026-09-10",
             "service_type": "OIL", "outcome": None, "parts_used": None,
             "dtc_codes": None, "per_vin_count": 2},
            {"vin": "X", "service_id": "SVC-002", "service_date": "2026-09-10",
             "service_type": "TIRE", "outcome": None, "parts_used": None,
             "dtc_codes": None, "per_vin_count": 2},
        ],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    items = result["recent"] or []
    assert len(items) == 2
    assert items[0]["id"] == "SVC-002", (
        f"Same-date items sorted by id desc (SVC-002 > SVC-001); "
        f"got ids={[i['id'] for i in items]}"
    )
    assert items[1]["id"] == "SVC-001"


def test_fg24_recent_due_group_sort_correctness():
    """W7: items within the overdue group are sorted by dueDate ascending.

    A separate group-ordering test: overdue with later dueDate still comes BEFORE due.
    Mutation: merge overdue and due into one dueDate-sorted list → this specific
    case where overdue.dueDate > due.dueDate would flip the order.
    (Also a mutation guard for R8.)
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[
            {
                "vin": "X", "task_code": "LATER_OVERDUE", "status": "overdue",
                "data_as_of": "2026-10-25", "snapshot_date": "2026-10-25",
                "row_count": 2, "copy_rows": 2,
                "next_due_date": "2026-10-20",  # later than EARLIER_DUE's 2026-10-05
                "next_due_miles": None, "last_done_date": None,
            },
            {
                "vin": "X", "task_code": "EARLIER_DUE", "status": "due",
                "data_as_of": "2026-10-25", "snapshot_date": "2026-10-25",
                "row_count": 2, "copy_rows": 2,
                "next_due_date": "2026-10-05",  # earlier date but 'due' not 'overdue'
                "next_due_miles": None, "last_done_date": None,
            },
        ],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[],
    )
    items = result["openItems"] or []
    assert len(items) == 2
    assert items[0]["task"] == "LATER_OVERDUE", (
        "Overdue must precede due regardless of dueDate order; "
        f"got tasks={[i['task'] for i in items]}"
    )
    assert items[0]["status"] == "overdue"
    assert items[1]["status"] == "due"


def test_fg24_recent_cms_projection_reads_category():
    """W7: CMS recent items use category as type; job must project category from DDB.

    This test verifies derive_service uses r.get('category'), not some other key.
    Mutation: use r.get('type') instead → always None (DDB has no 'type' key).
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[{
            "vehicleId": "VEH-1", "serviceDate": "2026-10-01",
            "status": "COMPLETED",
            "category": "RECALL_REPAIR",
            # no 'type' key
        }],
    )
    cms_items = [i for i in (result["recent"] or []) if i["source"] == "cms_service"]
    assert cms_items, "Expected CMS recent item"
    assert cms_items[0]["type"] == "RECALL_REPAIR", (
        f"CMS type must come from 'category' field; got {cms_items[0]['type']!r}"
    )


# ── Task 1.2: writer-row dedup (spec § D5) ───────────────────────────────────
# A DMS RO whose ro_id equals a CMS row's serviceId with provenance
# "dms_repair_order" must be dropped from closed_dms so the visit is counted
# once (through the CMS row).

# DMS RO that has a matching CMS writer row
_DMS_RO_WRITER_MATCH = {
    "ro_id": "RO-OWNER-20261115-001",
    "opened_at": "2026-11-14",
    "closed_at": "2026-11-15",
    "status": "Delivered",
}

# CMS writer row (provenance = "dms_repair_order", serviceId = same as ro_id above)
_CMS_WRITER_ROW = {
    "serviceId": "RO-OWNER-20261115-001",   # matches _DMS_RO_WRITER_MATCH.ro_id
    "serviceDate": "2026-11-15T14:30:00.000000+00:00",
    "status": "COMPLETED",
    "category": "REPAIR",
    "provenance": "dms_repair_order",
}

# CMS row with the same serviceId but a different provenance — must NOT dedup
_CMS_NON_WRITER_ROW = {
    "serviceId": "RO-OWNER-20261115-001",   # same id; different provenance
    "serviceDate": "2026-11-15",
    "status": "COMPLETED",
    "category": "REPAIR",
    "provenance": "manual",
}


def test_dms_ro_with_writer_row_counted_once():
    """A DMS RO whose ro_id matches a writer row (provenance 'dms_repair_order')
    is counted once: via the CMS row.  The DMS ro_id is dropped from closed_dms
    so it does NOT contribute a second count or a second recent item.

    completed = 0 (ADP) + 0 (DMS, deduped) + 1 (CMS writer row) = 1.
    recent has exactly one item, source='cms_service'.

    Mutation (provenance check removed): completed=2 (DMS+CMS both counted).
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[_DMS_RO_WRITER_MATCH],
        cms_service_history=[_CMS_WRITER_ROW],
    )
    assert result["completed"] == 1, (
        f"Writer-row dedup: completed must be 1 (CMS row); got {result['completed']}. "
        "If 2: provenance check is missing."
    )
    recent = result["recent"] or []
    assert len(recent) == 1, (
        f"Writer-row dedup: exactly 1 recent item; got {len(recent)}: {recent}"
    )
    assert recent[0]["source"] == "cms_service", (
        f"Deduped visit must appear as 'cms_service', not 'dealer_repair_order'; "
        f"got {recent[0]['source']!r}"
    )


def test_non_writer_provenance_does_not_drop_dms_ro():
    """A CMS row whose provenance is NOT 'dms_repair_order' must NOT dedup the DMS RO.

    Both the DMS RO and the CMS row count independently → completed = 2.

    Mutation (dedup by serviceId alone, ignoring provenance): completed=1 (wrong).
    """
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[_DMS_RO_WRITER_MATCH],      # closed_at set → counts
        cms_service_history=[_CMS_NON_WRITER_ROW],      # provenance != "dms_repair_order"
    )
    assert result["completed"] == 2, (
        f"Non-writer provenance: both DMS and CMS must count; got {result['completed']}. "
        "If 1: provenance check is too broad (deduping on id alone)."
    )


def test_writer_row_completedAsOf_uses_cms_date():
    """completedAsOf uses the CMS writer row's serviceDate when the DMS RO is deduped.

    _DMS_RO_WRITER_MATCH.closed_at = '2026-11-15' (would be latest if counted).
    _CMS_WRITER_ROW.serviceDate = '2026-11-15T14:30:00.000000+00:00' (the writer's date).
    After dedup the DMS row is gone; completedAsOf comes from the CMS date.

    Mutation (dedup by vehicle instead of ro_id): DMS RO stays, closed_at='2026-11-15'
    is used; test may still pass for this fixture because dates are equal.
    Use a fixture where dates differ: an older DMS date + a newer writer date.
    """
    d = _import_derive()
    # Give the DMS row a closed_at OLDER than the writer row's serviceDate
    dms_older = {
        "ro_id": "RO-OWNER-20261110-002",
        "opened_at": "2026-11-08",
        "closed_at": "2026-11-10",    # older date
        "status": "Delivered",
    }
    cms_writer_newer = {
        "serviceId": "RO-OWNER-20261110-002",   # same ro_id → deduped
        "serviceDate": "2026-11-14",             # newer date than DMS closed_at
        "status": "COMPLETED",
        "category": "REPAIR",
        "provenance": "dms_repair_order",
    }
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[dms_older],
        cms_service_history=[cms_writer_newer],
    )
    assert result["completedAsOf"] == "2026-11-14", (
        f"completedAsOf must come from CMS writer date '2026-11-14' (DMS row deduped); "
        f"got {result['completedAsOf']!r}"
    )
    # Confirm completed=1 (not 2)
    assert result["completed"] == 1


def test_writer_dedup_drops_only_the_matching_ro():
    """Only the RO the writer row names leaves the DMS list; another RO on the car still counts.

    Mutant guarded: dropping every DMS RO whenever any writer row exists.
    """
    d = _import_derive()
    other = {"ro_id": "RO-OTHER-1", "opened_at": "2026-10-01", "closed_at": "2026-10-02", "status": "Invoiced"}
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[_DMS_RO_WRITER_MATCH, other],
        cms_service_history=[{**_CMS_WRITER_ROW, "serviceDate": "2026-11-15"}],
    )
    assert result["completed"] == 2
    by_source = sorted((i["source"], i["date"], i["type"], i["id"]) for i in result["recent"])
    assert by_source == [
        ("cms_service", "2026-11-15", "REPAIR", None),
        ("dealer_repair_order", "2026-10-02", None, "RO-OTHER-1"),
    ]


def test_closed_owner_ro_with_writer_row_still_counts_once():
    """A Closed owner RO is not in the DMS list (reader keeps Ready/Delivered/Invoiced), but its
    writer row is, so the visit still counts once with the writer's date and category."""
    d = _import_derive()
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[{**_CMS_WRITER_ROW, "serviceDate": "2026-11-15", "category": "REPAIR"}],
    )
    assert result["completed"] == 1
    assert result["completedAsOf"] == "2026-11-15"
    assert [(i["source"], i["date"], i["type"]) for i in result["recent"]] == [
        ("cms_service", "2026-11-15", "REPAIR")
    ]


# ── F1.2: writer-row dedup by serviceId ──────────────────────────────────────

def test_service_writer_rows_deduped_by_service_id():
    """Two CMS writer rows with the same serviceId count as one (derive suggestion).

    Mutation: remove the dedup → completed counts both rows → 2 instead of 1; test fails.
    """
    d = _import_derive()
    dup_row = {
        "serviceId": "RO-OWN-dupe001",
        "provenance": "dms_repair_order",
        "serviceDate": "2026-10-10",
    }
    result = d.derive_service(
        pm_rows=[],
        avx_action_items=[],
        service_records=[],
        dms_repair_orders=[],
        cms_service_history=[dup_row, dict(dup_row)],  # same serviceId twice
    )
    assert result["completed"] == 1, (
        f"Expected 1 (deduped), got {result['completed']}"
    )
