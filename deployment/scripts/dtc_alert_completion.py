# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""After a script clears DTC rows, complete the code's open maintenance alerts, but only
when no row of the code is still active on the vehicle.

spec: .kiro/specs/2026-11-12-alert-completion-followons/spec.md (Decision 1)

"Mark cleared" and the remote clear mark every active row of a code, then complete the
code's OPEN/SCHEDULED/IN_PROGRESS alerts (spec 2026-11-12-dtc-clear-completes-alert). The
ops scripts clear a subset of a code's rows (stale rows, coolant-rule rows, the last 24 h),
so a code can keep an active row after the script ran. That code is still a fault in CMS;
completing its alert would hide it from DMS's owner bookings. So this reads every row of
the code (consistent, all pages) and completes the alerts only when none is active by the
readers' rule.

The read and the write are main_api's own (`dtc_clear.code_rows`, `dtc_clear.active`,
`dtc_clear.complete_code_alerts`), imported rather than copied. The main_api directory is
appended to ``sys.path`` (not prepended), so a script module of the same name would win;
none collides today, and ``dtc_clear`` imports only ``vehicle_health`` from it.

Call this only after the code's row writes on this run ended without an error.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_MAIN_API_DIR = os.path.abspath(os.path.join(
    _HERE, "..", "..", "modules", "cms_ui", "source", "handlers", "main_api",
))
if _MAIN_API_DIR not in sys.path:
    sys.path.append(_MAIN_API_DIR)

import dtc_clear  # noqa: E402  (main_api)

# A same-named module earlier on sys.path would win and could skip the active-rows gate;
# fail at import instead (security review cycle 1, suggestion).
if os.path.realpath(dtc_clear.__file__) != os.path.realpath(os.path.join(_MAIN_API_DIR, "dtc_clear.py")):
    raise ImportError(f"dtc_clear resolved to {dtc_clear.__file__}, not main_api's")


def _result(outcome, completed=0, errors=0, active_rows=0):
    return {"outcome": outcome, "completed": completed, "errors": errors, "activeRows": active_rows}


def complete_alerts_after_clear(dtc_table, alerts_table, vehicle_id, code, now_iso):
    """Complete the vehicle's open alerts of `code` raised by `now_iso`, if no row of the
    code is active.

    `now_iso` is the run's clear instant, an ISO 8601 time with a UTC offset; it bounds the
    alerts (`timestamp <=`) and is stored as their `updatedAt`.

    Returns ``{"outcome", "completed", "errors", "activeRows"}``; never raises:
      - ``completed``: every row of the code is cleared; ``completed`` alerts were written
        (0 when none was open).
      - ``kept``: ``activeRows`` rows of the code are still active; no alert is read or written.
      - ``error``: the instant was naive or unparseable, the rows read failed (errors=1, no
        alert touched), or the alert completion reported ``errors`` (``completed`` still counts
        the alerts it did write).
      - ``skipped``: `code` is not a non-empty string (no alert carries such a code).
    """
    if not isinstance(code, str) or not code:
        return _result("skipped")
    try:
        if datetime.fromisoformat(now_iso).tzinfo is None:
            return _result("error", errors=1)
    except (TypeError, ValueError):
        return _result("error", errors=1)
    try:
        still_active = dtc_clear.active(dtc_clear.code_rows(dtc_table, vehicle_id, code))
    except Exception:  # noqa: BLE001  (reported as an error, never raised)
        return _result("error", errors=1)
    if still_active:
        return _result("kept", active_rows=len(still_active))
    try:
        completed, errors = dtc_clear.complete_code_alerts(alerts_table, vehicle_id, code, now_iso)
    except Exception:  # noqa: BLE001  (complete_code_alerts doesn't raise; belt and braces)
        return _result("error", errors=1)
    return _result("error" if errors else "completed", completed=completed, errors=errors)
