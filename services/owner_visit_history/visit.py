"""
Pure visit-rendering module for owner-visit-history.
No I/O; all tables are module-level constants so tests can pin them.
stdlib only; no boto3.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

# ── Fixed tables (module-level so tests can pin them) ────────────────────────

#: Copied from AVX agents/supervisor/tools/owner_repair_status.py REPAIR_WORDS,
#: first letter of each value capitalised.
WORK_WORDS: dict[str, str] = {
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

PAID_BY: dict[str, str] = {
    "customer_pay": "Customer pay",
    "warranty":     "Warranty",
    "recall":       "Recall",
    "rsa":          "Roadside assistance",
    "internal":     "Paid by the dealer",
}

#: Labor operations that count a visit as SCHEDULED, so the owner's "service due" moves.
#: Copied from DMS ``source/reference/labor_operations.json``: the operations marked
#: ``"maintenance": true`` (DMS ``repair_estimate.maintenance_operations()``, added in DMS ``6fa8670``).
#: ``tests/test_visit.py`` pins this set; ``tests/test_maintenance_ops_dms_pin.py`` compares it with DMS's file
#: when the DMS repo sits next to this one (``DMS_REPO_PATH`` overrides the path).
MAINTENANCE_OPS: frozenset[str] = frozenset({
    "BRAKE-INSPECTION",
    "CABIN-FILTER-REPLACE",
    "HV-BATTERY-CHECK",
    "OIL-CHANGE",
    "SCHEDULED-MAINTENANCE",
    "TIRE-ROTATION",
})

# ── Internal regexes / constants ─────────────────────────────────────────────

_FAULT_CODE_RE = re.compile(r"^[PCBU][0-9A-F]{4}$")
#: Copied from AVX agents/supervisor/tools/owner_repair_status.py.
_DEALER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .,'&()-]{0,59}$")
_GENERIC_DEALER = "your Meridian dealer"

_NOT_DONE: frozenset[str] = frozenset({"recommended", "declined"})
_FINISHED: frozenset[str] = frozenset({"Delivered", "Invoiced", "Closed"})
_FROM_READY: frozenset[str] = frozenset({"Ready", "Delivered", "Invoiced"})

# ── Public API ────────────────────────────────────────────────────────────────


def eligibility(ro: dict, *, from_status: str, to_status: str) -> str | None:
    """Return None when the RO is eligible to become a history row, else a reason code.

    Reason codes: not_retail, fleet_booking, not_ro_partition, cancelled,
    not_finished, closed_unfinished, status_moved.
    """
    if ro.get("customer_type") != "retail":
        return "not_retail"
    if ro.get("initiated_by") == "cms_booking":
        return "fleet_booking"
    if ro.get("ro_partition") != "RO":
        return "not_ro_partition"
    if ro.get("cancelled_at"):
        return "cancelled"
    if to_status not in _FINISHED:
        return "not_finished"
    if to_status == "Closed" and from_status not in _FROM_READY:
        return "closed_unfinished"
    if ro.get("status") not in _FINISHED:
        return "status_moved"
    return None


def _work_label(line: dict) -> str:
    """Translate a repair-order line to a fixed work label; never uses free-text."""
    op = line.get("labor_op")
    if not isinstance(op, str):
        op = ""
    if op in WORK_WORDS:
        return WORK_WORDS[op]
    code = line.get("fault_code")
    if not isinstance(code, str):
        code = ""
    if _FAULT_CODE_RE.fullmatch(code):
        return f"Work for fault code {code}"
    return "Other work"


def _pay_type(line: dict) -> str:
    """The line's ``pay_type`` when it is a string, else "" (DMS stores lines as sent)."""
    pt = line.get("pay_type")
    return pt if isinstance(pt, str) else ""


def _line_no(line: dict) -> int | None:
    """The line's ``line_no`` as an int (DynamoDB returns Decimal), or None when absent or odd."""
    raw = line.get("line_no")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value == raw else None


def _line_sort_key(line: dict) -> tuple:
    """Numbered lines first in number order; unnumbered lines keep their stored order after them."""
    no = _line_no(line)
    return (0, no) if no is not None else (1, 0)


def render(ro: dict, dealer_name: str) -> dict:
    """Render visit content from a repair-order dict and a raw dealer name string.

    Returns a dict with keys: lines, recommended, description, category,
    warrantyApplied, provider.
    """
    all_lines: list[dict] = [ln for ln in (ro.get("lines") or []) if isinstance(ln, dict)]

    def _is_not_done(ln: dict) -> bool:
        ls = ln.get("line_status")
        return isinstance(ls, str) and ls in _NOT_DONE

    done = sorted([ln for ln in all_lines if not _is_not_done(ln)], key=_line_sort_key)
    not_done = sorted([ln for ln in all_lines if _is_not_done(ln)], key=_line_sort_key)

    done_items = [
        {
            "lineNo": _line_no(ln),
            "work": _work_label(ln),
            "paidBy": PAID_BY.get(_pay_type(ln), "Ask your dealer"),
        }
        for ln in done
    ]
    rec_items = [
        {
            "lineNo": _line_no(ln),
            "work": _work_label(ln),
        }
        for ln in not_done
    ]

    n = len(done_items)
    if n == 0:
        description = "Dealer visit"
    elif n == 1:
        description = done_items[0]["work"]
    else:
        more = n - 1
        description = f"{done_items[0]['work']} and {more} more item{'' if more == 1 else 's'}"

    category = (
        "SCHEDULED"
        if any(isinstance(ln.get("labor_op"), str) and ln["labor_op"] in MAINTENANCE_OPS for ln in done)
        else "REPAIR"
    )

    warranty_applied = any(
        _pay_type(ln) in {"warranty", "recall"} for ln in done
    )

    provider = (
        dealer_name
        if isinstance(dealer_name, str) and _DEALER_NAME_RE.fullmatch(dealer_name)
        else _GENERIC_DEALER
    )

    return {
        "lines": done_items,
        "recommended": rec_items,
        "description": description,
        "category": category,
        "warrantyApplied": warranty_applied,
        "provider": provider,
    }


def _normalise_dt(dt_str: str) -> str:
    """Normalise a datetime string to YYYY-MM-DDTHH:MM:SS.ffffff+00:00."""
    s = dt_str
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


#: Exact set of keys the history row carries (spec § A, history_row).
HISTORY_ROW_KEYS: frozenset[str] = frozenset({
    "vehicleId", "serviceDate", "vin", "serviceId", "status", "category",
    "serviceType", "description", "provider", "providerType", "dealerId",
    "warrantyApplied", "source", "createdVia", "provenance",
    "serviceDetails", "writtenAt",
})


def history_row(
    *,
    vehicle_id: str,
    changed_at: str,
    vin: str,
    ro_id: str,
    dealer_id: str,
    ro_status: str,
    rendered: dict,
    written_at: str,
) -> dict:
    """Assemble the DynamoDB service-history row from identity fields and rendered content."""
    return {
        "vehicleId":      vehicle_id,
        "serviceDate":    _normalise_dt(changed_at),
        "vin":            vin,
        "serviceId":      ro_id,
        "status":         "COMPLETED",
        "category":       rendered["category"],
        "serviceType":    "DEALER_VISIT",
        "description":    rendered["description"],
        "provider":       rendered["provider"],
        "providerType":   "Dealer",
        "dealerId":       dealer_id,
        "warrantyApplied": rendered["warrantyApplied"],
        "source":         "dms-repair-order",
        "createdVia":     "owner-visit-history",
        "provenance":     "dms_repair_order",
        "serviceDetails": {
            "lines":       rendered["lines"],
            "recommended": rendered["recommended"],
            "roStatus":    ro_status,
        },
        "writtenAt":      written_at,
    }
