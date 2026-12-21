"""Pure derivation functions for vehicle snapshot values.

No I/O, no boto3, no clock reads. All dates come from inputs.
basis is always 'history' for every derivation in this module.
"""
from datetime import date as _date


def latest_energy_row(rows: list) -> dict | None:
    """Return the row with the latest usage_date; None if rows is empty.

    Picks by usage_date string comparison (ISO-8601), never by battery_age_days.
    """
    if not rows:
        return None
    return max(rows, key=lambda r: r["usage_date"])


def derive_odometer(
    start_mi: float | None,
    daily_usage: list,
    in_service_date: str | None = None,
) -> dict:
    """Derive odometer (start_mi + Σ miles_driven).

    Rows before in_service_date are excluded (spec § D2).
    asOf = latest usage_date, or in_service_date when daily_usage is empty
    but in_service_date is known, else None.
    """
    if start_mi is None:
        return {"value": None, "asOf": None, "basis": "history"}

    rows = daily_usage
    if in_service_date is not None:
        rows = [r for r in daily_usage if r["usage_date"] >= in_service_date]

    if rows:
        value = start_mi + sum(r["miles_driven"] for r in rows)
        as_of = max(r["usage_date"] for r in rows)
    else:
        value = start_mi
        as_of = in_service_date  # None if not given

    return {"value": value, "asOf": as_of, "basis": "history"}


def derive_battery_age(
    in_service_date: str,
    energy_row: dict | None,
) -> dict:
    """Derive battery age = (usage_date − in_service_date).days.

    Day-0 convention: age is 0 on the in-service day itself.
    Ignores energy_row['battery_age_days'] entirely (spec § D2, C1 mutation guard).
    """
    if energy_row is None:
        return {"value": None, "asOf": None, "basis": "history"}

    usage_date = energy_row["usage_date"]
    age = (_date.fromisoformat(usage_date) - _date.fromisoformat(in_service_date)).days
    return {"value": age, "asOf": usage_date, "basis": "history"}


def derive_battery_health(energy_row: dict | None) -> dict:
    """Derive battery state of health from state_of_health_pct."""
    if energy_row is None:
        return {"value": None, "asOf": None, "basis": "history"}
    return {
        "value": energy_row["state_of_health_pct"],
        "asOf": energy_row["usage_date"],
        "basis": "history",
    }


def derive_battery_charge(energy_row: dict | None) -> dict:
    """Derive battery charge from end_soc_pct.

    0.0 is a real reading and must not become None (spec § D6).
    """
    if energy_row is None:
        return {"value": None, "asOf": None, "basis": "history"}
    return {
        "value": energy_row["end_soc_pct"],
        "asOf": energy_row["usage_date"],
        "basis": "history",
    }


# Open statuses for AVX service-booking items (decision 2026-10-22 ~17:40Z)
_AVX_OPEN_STATUSES = frozenset(
    {"pending", "approved", "auto_approved", "blocked", "stalled"}
)
# Service-booking action kinds that count toward the open tally (spec § D2)
_AVX_SERVICE_KINDS = frozenset({"book_fleet_service", "book_recall_service"})

# W2 (cycle 2): map raw action_kind to human-readable label (decisions ~22:25Z)
_ACTION_KIND_LABELS: dict[str, str] = {
    "book_fleet_service": "Fleet service booking",
    "book_recall_service": "Recall service booking",
}


def derive_service(
    pm_rows: list | None,
    avx_action_items: list | None,
    service_records: list | None,
    dms_repair_orders: list | None,
    cms_service_history: list | None,
) -> dict:
    """Derive service open/completed counts plus openItems and recent lists.

    open = PM overdue/due + AVX pending-open service-booking actions.
    openItems = sorted list of open items (overdue before due, then FI queue),
                capped at 10; null when open is null.
    openItemsTotal = open count (untruncated, for "showing N of M" UI text).
    None input → null (spec § D6 failed-read rule).
    unknown status on any AVX item → open null (decision 2026-10-22 ~17:40Z).
    completed counts all three completed-service sources; any None → null.
    recent = up to 10 latest completed items from all three sources, newest first;
             null when completed is null.
    F3.8: only closed DMS ROs (closed_at is not None) count as completed.
    FG24 contract: decisions.md 2026-10-26 ~19:55Z.
    """
    # ---- open ----
    if pm_rows is None or avx_action_items is None:
        open_count = None
        open_as_of = None
    elif any(r.get("status") == "unknown" for r in avx_action_items):
        open_count = None
        open_as_of = None
    else:
        pm_open = sum(1 for r in pm_rows if r.get("status") in ("overdue", "due"))
        avx_open = sum(
            1 for r in avx_action_items
            if r.get("action_kind") in _AVX_SERVICE_KINDS
            and r.get("status") in _AVX_OPEN_STATUSES
        )
        open_count = pm_open + avx_open
        pm_dates = [r["data_as_of"] for r in pm_rows if r.get("data_as_of")]
        open_as_of = max(pm_dates) if pm_dates else None

    # ---- openItems (contract: overdue before due, then FI queue; sorted by dueDate asc
    #      within each group; capped at 10) ----
    if open_count is None:
        open_items: list | None = None
        open_items_total: int | None = None
    else:
        _overdue: list[dict] = []
        _due: list[dict] = []
        for r in (pm_rows or []):
            status = r.get("status")
            if status not in ("overdue", "due"):
                continue
            item = {
                "source": "maintenance_plan",
                "task": r.get("task_code"),
                "status": status,
                "dueDate": r.get("next_due_date"),
                "dueMiles": r.get("next_due_miles"),
                "lastDone": r.get("last_done_date"),
            }
            if status == "overdue":
                _overdue.append(item)
            else:
                _due.append(item)

        def _due_date_task_key(item: dict) -> tuple:
            """Sort key: (dueDate or sentinel, task) for deterministic order (S4)."""
            return (item["dueDate"] or "9999-99-99", item["task"] or "")

        _overdue.sort(key=_due_date_task_key)
        _due.sort(key=_due_date_task_key)

        _fi: list[dict] = [
            {
                "source": "fi_queue",
                "task": _ACTION_KIND_LABELS.get(r.get("action_kind"), r.get("action_kind")),
                "status": r.get("status"),
                "dueDate": None,
                "dueMiles": None,
                "lastDone": None,
            }
            for r in (avx_action_items or [])
            if r.get("action_kind") in _AVX_SERVICE_KINDS
            and r.get("status") in _AVX_OPEN_STATUSES
        ]
        # S4: FI items sorted by task label (all have null dueDate)
        _fi.sort(key=lambda i: i["task"] or "")
        all_open_items = _overdue + _due + _fi
        open_items = all_open_items[:10]
        open_items_total = open_count

    # ---- completed ----
    if service_records is None or dms_repair_orders is None or cms_service_history is None:
        completed = None
        completed_as_of = None
        recent: list | None = None
    else:
        closed_dms = [r for r in dms_repair_orders if r.get("closed_at") is not None]
        # spec § D5: DMS ROs that have a CMS writer row (provenance "dms_repair_order")
        # are counted once — through the CMS row.  Drop matching ro_ids from closed_dms
        # so the visit is not counted twice.
        # Dedup writer rows by serviceId first (guards against two rows for one RO if the
        # ledger were ever lost).
        _seen_svc_ids: set = set()
        _deduped_cms: list = []
        for _r in cms_service_history:
            if _r.get("provenance") == "dms_repair_order":
                _sid = _r.get("serviceId")
                if _sid:
                    if _sid in _seen_svc_ids:
                        continue
                    _seen_svc_ids.add(_sid)
            _deduped_cms.append(_r)
        cms_service_history = _deduped_cms
        writer_ids: frozenset[str] = frozenset(_seen_svc_ids)
        closed_dms = [r for r in closed_dms if r.get("ro_id") not in writer_ids]
        # Use per_vin_count when present (accurate total even when list is capped at 10);
        # fall back to len(service_records) for backward-compat with old-format fixtures.
        if service_records:
            _pvc = service_records[0].get("per_vin_count")
            adp_count = _pvc if _pvc is not None else len(service_records)
        else:
            adp_count = 0
        completed = adp_count + len(closed_dms) + len(cms_service_history)
        all_dates = (
            [r["service_date"] for r in service_records if r.get("service_date")]
            + [r["closed_at"] for r in closed_dms]
            + [r["serviceDate"] for r in cms_service_history if r.get("serviceDate")]
        )
        completed_as_of = max(all_dates) if all_dates else None

        # ---- recent: combine all completed sources, sort newest first, cap 10 ----
        recent_items: list[dict] = []
        for r in service_records:
            recent_items.append({
                "source": "service_record",
                "date": r.get("service_date"),
                "type": r.get("service_type"),
                "outcome": r.get("outcome"),
                "parts": r.get("parts_used"),
                "codes": r.get("dtc_codes"),
                "id": r.get("service_id"),
            })
        for r in closed_dms:
            recent_items.append({
                "source": "dealer_repair_order",
                "date": r.get("closed_at"),
                "type": None,          # decisions ~22:25Z: type null; outcome = RO status
                "outcome": r.get("status"),
                "parts": None,
                "codes": None,
                "id": r.get("ro_id"),
            })
        for r in cms_service_history:
            _svc_date = r.get("serviceDate")
            if not _svc_date:  # S3: no-serviceDate rows count in completed but not recent
                continue
            recent_items.append({
                "source": "cms_service",
                "date": _svc_date,
                "type": r.get("category") or None,  # S3: '' → None
                "outcome": None,
                "parts": None,
                "codes": None,
                "id": None,
            })
        # Sort newest first; ties by id descending
        recent_items.sort(
            key=lambda i: (i["date"] or "0000-00-00", i["id"] or ""),
            reverse=True,
        )
        recent = recent_items[:10]

    return {
        "open": open_count,
        "openAsOf": open_as_of,
        "openItems": open_items,
        "openItemsTotal": open_items_total,
        "completed": completed,
        "completedAsOf": completed_as_of,
        "recent": recent,
        "basis": "history",
    }


def derive_faults(fault_rows: list | None) -> dict:
    """Derive open and history fault counts, per fault code.

    Rows are ADP ``vehicle_fault_status_daily`` rows for one car (the daily copy of
    the ``vehicle_fault_status`` view FI reads): one per (vin, code), with ``status``
    ``'open'`` or ``'cleared'`` by the view's rule (a qualifying DMS repair dated on
    or after the latest sighting clears the code; ADP G6-D1, user decision
    2026-10-17, chosen for the snapshot 2026-10-24).

    None → null (failed read).  [] → 0 (successful read with zero results).
    open = distinct codes whose status is exactly 'open' (FI's rule).
    history = distinct codes the car has had.
    asOf = latest last_seen (ISO-8601 date string).
    """
    if fault_rows is None:
        return {"open": None, "history": None, "asOf": None, "basis": "history"}
    if not fault_rows:
        return {"open": 0, "history": 0, "asOf": None, "basis": "history"}

    open_count = len({r.get("code") for r in fault_rows if r.get("status") == "open"})
    history = len({r.get("code") for r in fault_rows})
    seen = [r["last_seen"] for r in fault_rows if r.get("last_seen")]
    as_of = max(seen) if seen else None
    return {"open": open_count, "history": history, "asOf": as_of, "basis": "history"}
