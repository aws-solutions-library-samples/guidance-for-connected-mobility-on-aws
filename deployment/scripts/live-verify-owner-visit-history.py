#!/usr/bin/env python3
"""Live check for the owner-visit history writer (spec 2026-11-13-owner-after-visit § F, task 4.1).

Dry run by default: prints every write it would make. Writes only with LIVE_TESTS=1 and --apply.

What it does on staging (us-west-2), on one owner test car:
  A. A retail owner repair order at dealer-portland with two done lines and one recommended line, moved
     Draft -> InProgress -> Ready -> Delivered -> Closed through DMS's own dealer PATCH Lambda (so DMS publishes
     the real dms.ro.status_changed events). Expects exactly one CMS service-history row with the rendered lines,
     visible through AVX's service-history Lambda, and still one after Closed.
  B. A second owner RO moved Draft -> Closed (a cancel): expects no row.
  C. The snapshot rule on the real rows (read-only): the visit counts once.
Cleanup (always): both ROs stay Closed (never deleted); the test history rows and ledger items are deleted.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Key

REGION = "us-west-2"
FORBIDDEN_VINS = {"MRDN0000000000015"}  # video o4's car
DEALER = "dealer-portland"
RO_TABLE = "dms-staging-repair-orders"
HIST_TABLE = "cms-staging-storage-service-history"
LEDGER_TABLE = "cms-staging-owner-visit-ledger"
VEH_TABLE = "cms-staging-storage-vehicles"
DMS_PATCH_FN = "DmsApiStack-staging-UpdateRepairOrderFn5125153E-crofUHorWirY"
AVX_HISTORY_FN = "vsa-staging-api-service-history"
LINES_A = [
    {"line_no": 1, "labor_op": "ABS-SENSOR-REPLACE-LF", "fault_code": "C0035", "description": "", "pay_type": "customer_pay"},
    {"line_no": 2, "labor_op": "TIRE-REPLACE", "description": "", "pay_type": "internal"},
    {"line_no": 3, "labor_op": "BRAKE-PAD-REPLACE", "description": "", "pay_type": "customer_pay",
     "line_status": "recommended"},
]
EXPECTED_LINES = [
    {"lineNo": 1, "work": "Left front wheel-speed sensor replacement", "paidBy": "Customer pay"},
    {"lineNo": 2, "work": "Tire replacement", "paidBy": "Paid by the dealer"},
]
EXPECTED_RECOMMENDED = [{"lineNo": 3, "work": "Brake pad replacement"}]
# --maintenance (issue 2026-12-08-maintenance-ops-empty): done line 2 is a DMS maintenance op, so the row is SCHEDULED
# ("service due" moves). WORK_WORDS has no label for it yet, so it renders "Other work".
MAINT_LINE_2 = {"line_no": 2, "labor_op": "TIRE-ROTATION", "description": "", "pay_type": "internal"}
MAINT_EXPECTED_LINE_2 = {"lineNo": 2, "work": "Other work", "paidBy": "Paid by the dealer"}

ddb = boto3.resource("dynamodb", region_name=REGION)
lam = boto3.client("lambda", region_name=REGION)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).strftime('%H:%M:%SZ')} {msg}", flush=True)


def owner_ro(ro_id: str, vin: str) -> dict:
    """Same shape as DMS owner_appointments.create_owner_repair_order_internal writes (Draft, retail)."""
    t = now()
    return {"ro_id": ro_id, "dealer_id": DEALER, "vehicle_vin": vin, "created_at": t, "opened_at": t,
            "updated_at": t, "status": "Draft", "ro_partition": "RO", "description": "Live check: owner visit",
            "requested_date": t[:10], "initiated_by": "avx_owner_assistant", "customer_type": "retail",
            "lines": [{"line_no": 1, "labor_op": "", "description": "Live check: owner visit",
                       "pay_type": "customer_pay"}], "pay_types": ["customer_pay"]}


def patch(ro_id: str, body: dict) -> dict:
    """DMS's dealer PATCH, invoked as API Gateway would after the Cognito authorizer (service advisor at the dealer)."""
    event = {"httpMethod": "PATCH", "pathParameters": {"dealerId": DEALER, "roId": ro_id}, "body": json.dumps(body),
             "requestContext": {"authorizer": {"claims": {"sub": "live-verify-owner-visit", "cognito:groups":
                                                         "service-advisor", "custom:dealerIds": DEALER}}}}
    out = json.loads(lam.invoke(FunctionName=DMS_PATCH_FN, Payload=json.dumps(event))["Payload"].read())
    if out.get("statusCode") != 200:
        raise RuntimeError(f"PATCH {ro_id} {body} -> {out.get('statusCode')} {out.get('body')}")
    return out


def rows_for(vehicle_id: str, ro_id: str) -> list[dict]:
    items = ddb.Table(HIST_TABLE).query(KeyConditionExpression=Key("vehicleId").eq(vehicle_id), ConsistentRead=True)
    return [i for i in items.get("Items", []) if i.get("serviceId") == ro_id]


def wait_rows(vehicle_id: str, ro_id: str, want: int, secs: int) -> list[dict]:
    deadline = time.time() + secs
    while True:
        rows = rows_for(vehicle_id, ro_id)
        if len(rows) >= want or time.time() > deadline:
            return rows
        time.sleep(5)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vin", default="MRDCW01H8PC00V7RD")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--maintenance", action="store_true",
                    help="done line 2 is TIRE-ROTATION (a DMS maintenance op); expect category SCHEDULED")
    a = ap.parse_args()
    if a.vin in FORBIDDEN_VINS:
        print("refused: that car is reserved for video o4", file=sys.stderr)
        return 2
    apply = a.apply and os.environ.get("LIVE_TESTS") == "1"
    ro_a = f"RO-OWN-LV{secrets.token_hex(6).upper()}"
    ro_b = f"RO-OWN-LV{secrets.token_hex(6).upper()}"
    plan = [f"put Draft retail RO {ro_a} and {ro_b} on {a.vin} at {DEALER} ({RO_TABLE})",
            f"PATCH {ro_a}: lines (3) + InProgress, Ready, Delivered, Closed via {DMS_PATCH_FN}",
            f"PATCH {ro_b}: Closed (cancel)",
            f"cleanup: delete {HIST_TABLE} rows with serviceId in ({ro_a}, {ro_b}) and their {LEDGER_TABLE} items; "
            "ROs stay Closed"]
    for p in plan:
        print(("WRITE " if apply else "WOULD ") + p)
    if not apply:
        print("dry run (set LIVE_TESTS=1 and pass --apply to write)")
        return 0

    veh = ddb.Table(VEH_TABLE).get_item(Key={"vehicleId": a.vin}).get("Item") or {}
    assert (veh.get("attributes") or {}).get("fleetType") == "oem-owner", "test car must be an owner car"
    vehicle_id = a.vin
    lines_a = [LINES_A[0], MAINT_LINE_2, LINES_A[2]] if a.maintenance else LINES_A
    expected_lines = [EXPECTED_LINES[0], MAINT_EXPECTED_LINE_2] if a.maintenance else EXPECTED_LINES
    expected_category = "SCHEDULED" if a.maintenance else "REPAIR"
    results: dict = {"vin": a.vin, "ro_a": ro_a, "ro_b": ro_b, "maintenance": a.maintenance, "started": now()}
    try:
        for ro in (ro_a, ro_b):
            ddb.Table(RO_TABLE).put_item(Item=owner_ro(ro, a.vin), ConditionExpression="attribute_not_exists(ro_id)")
        log(f"put {ro_a}, {ro_b}")
        patch(ro_a, {"lines": lines_a, "status": "InProgress"})
        patch(ro_a, {"status": "Ready"})
        assert not wait_rows(vehicle_id, ro_a, 1, 20), "a row appeared at Ready"
        t_delivered = time.time()
        patch(ro_a, {"status": "Delivered"})
        log("A: Delivered")
        rows = wait_rows(vehicle_id, ro_a, 1, 60)
        results["a_row_seconds"] = round(time.time() - t_delivered, 1)
        assert len(rows) == 1, f"A: expected one row, got {len(rows)}"
        row = rows[0]
        details = json.loads(json.dumps(row["serviceDetails"], default=int))
        assert details["lines"] == expected_lines, details["lines"]
        assert details["recommended"] == EXPECTED_RECOMMENDED, details["recommended"]
        assert row["description"] == "Left front wheel-speed sensor replacement and 1 more item", row["description"]
        assert row["provider"] == "Meridian of Portland" and row["category"] == expected_category, row["category"]
        assert row["status"] == "COMPLETED" and row["provenance"] == "dms_repair_order"
        assert row["warrantyApplied"] is False and "cost" not in row and "mileageAtService" not in row
        log(f"A: row at {row['serviceDate']} after {results['a_row_seconds']}s, lines exact")
        app = json.loads(lam.invoke(FunctionName=AVX_HISTORY_FN, Payload=json.dumps(
            {"httpMethod": "GET", "pathParameters": {"vehicleId": vehicle_id}}))["Payload"].read())
        completed = json.loads(app["body"])["completed"]
        assert [c["serviceId"] for c in completed if c.get("serviceId") == ro_a] == [ro_a], "not in the app's list"
        results["app_completed_has_visit"] = True
        log("A: in AVX service-history completed list")
        # C. Snapshot rule on the real rows (read-only), while A is Delivered so DMS's reader still returns it:
        # the job's own readers + derive_service must count A once (with the row) and once (without it).
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from services.vehicle_snapshot import derive, job

        def completed(drop_row: bool) -> int:
            cms = [r for r in job.read_cms_service_history(svc_table=ddb.Table(HIST_TABLE))
                   if r["vehicleId"] == vehicle_id and not (drop_row and r.get("serviceId") == ro_a)]
            dms = [r for r in job.read_dms_repair_orders(dms_table=ddb.Table(RO_TABLE)) if r["vehicle_vin"] == a.vin]
            assert any(r["ro_id"] == ro_a for r in dms), "DMS reader should still see A (Delivered)"
            raw = {"dms_ros": dms, "cms_svc_history": cms}
            job._normalize_completed_dates(raw)
            return derive.derive_service([], [], [], raw["dms_ros"], raw["cms_svc_history"])["completed"]

        with_row, without_row = completed(False), completed(True)
        results["snapshot_completed_with_and_without_row"] = [with_row, without_row]
        assert with_row == without_row, (with_row, without_row)
        log(f"C: snapshot rule counts A once (completed {with_row} with the row, {without_row} without)")
        patch(ro_a, {"status": "Closed"})
        time.sleep(30)
        assert len(rows_for(vehicle_id, ro_a)) == 1, "A: Closed added a row"
        led = ddb.Table(LEDGER_TABLE).get_item(Key={"ro_id": ro_a}, ConsistentRead=True).get("Item") or {}
        assert led.get("state") == "written", led
        log("A: Closed -> still one row, ledger written")
        patch(ro_b, {"status": "Closed"})
        time.sleep(30)
        assert not rows_for(vehicle_id, ro_b), "B: cancel wrote a row"
        assert not ddb.Table(LEDGER_TABLE).get_item(Key={"ro_id": ro_b}, ConsistentRead=True).get("Item")
        log("B: Draft -> Closed wrote nothing")
        results["passed"] = True
    finally:
        for ro in (ro_a, ro_b):
            for r in rows_for(vehicle_id, ro):
                ddb.Table(HIST_TABLE).delete_item(Key={"vehicleId": r["vehicleId"], "serviceDate": r["serviceDate"]})
            ddb.Table(LEDGER_TABLE).delete_item(Key={"ro_id": ro})
            item = ddb.Table(RO_TABLE).get_item(Key={"ro_id": ro}, ConsistentRead=True).get("Item")
            if item and item.get("status") != "Closed":
                patch(ro, {"status": "Closed"})
        results["cleaned"] = now()
        print(json.dumps(results, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
