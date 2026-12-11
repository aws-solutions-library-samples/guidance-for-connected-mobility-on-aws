"""seed_pm_schedules builds rows the compliance math counts as intended.

issues/2026-10-01-cms-ig-capture-defects/
"""
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))

import seed_pm_schedules as seed  # noqa: E402
from services.fleet_intelligence import pm  # noqa: E402

TODAY = date(2026, 10, 1)
VEHICLES = [{"vehicleId": f"VEH-MRDN-{i:04d}", "fleetId": "FLEET-A"} for i in range(1, 5)]


def test_rows_are_deterministic_and_dated():
    a = seed.build_schedules(VEHICLES, TODAY)
    b = seed.build_schedules(VEHICLES, TODAY)
    assert [r["scheduleId"] for r in a] == [r["scheduleId"] for r in b]
    assert len({r["scheduleId"] for r in a}) == len(a) == 12
    assert all(r["basis"] == "calendar" and r["nextDueDate"] for r in a)
    assert all(None not in r.values() for r in a)


def test_trailing_30_days_has_compliant_and_non_compliant():
    rows = seed.build_schedules(VEHICLES, TODAY)
    out = pm.compute_compliance(
        schedules=rows,
        completions=[c for r in rows for c in r.get("completions", [])],
        fleet_id="FLEET-A",
        window_start=(TODAY - timedelta(days=30)).isoformat(),
        window_end=TODAY.isoformat(),
    )
    assert out["total"] >= 6
    assert 0 < out["compliant"] < out["total"]
    assert out["non_compliant"] >= 2


def test_list_shows_every_status():
    rows = [pm.annotate_due_status(r, TODAY) for r in seed.build_schedules(VEHICLES, TODAY)]
    assert any(r["overdue"] for r in rows)
    assert any(not r["overdue"] and 0 <= r["daysUntilDue"] <= 7 for r in rows)
    assert any(r["daysUntilDue"] > 7 for r in rows)
