# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Athena-backed booking source for the live-tier planner.

Reads ``booking_requests`` for a fleet's location_ids on a single plan_date.
Call ``prefetch(fleet_id, location_ids, plan_date)`` once, then call
``bookings_for(vin, plan_date)`` for each rental vehicle.

Query shape, parameterisation, paging strategy, and the settled rule are
copied from ``deployment/scripts/backfill_managed_fleet_history.py``
(``AthenaBookingSource``, reviewed cycle 2).  Do NOT import that module.
"""
from __future__ import annotations

import re
import time as _time
from typing import Any

_LOCATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class AthenaBookingSource:
    """Read-once Athena booking source for a single plan_date.

    Usage::

        source = AthenaBookingSource(athena_client, database="...", workgroup="...")
        source.prefetch("demo-rental-carshare", "2026-10-06")
        bookings = source.bookings_for("VIN-ABC", "2026-10-06")
    """

    #: By fleet, not by location (Group 5 review cycle 2 W1: a vehicle's booking
    #: can sit at a location the caller did not list), and by overlap with a
    #: lookback (an overnight booking that started yesterday still covers today).
    _QUERY_TPL = (
        "SELECT vin, start_at, end_at, outcome, location_id"
        " FROM {database}.booking_requests"
        " WHERE fleet_id = ?"
        " AND date(start_at) >= date(?)"
        " AND date(start_at) <= date(?)"
        " AND date(end_at) >= date(?)"
    )
    LOOKBACK_DAYS: int = 30

    def __init__(
        self,
        athena_client: Any,
        *,
        database: str,
        workgroup: str,
        poll=_time.sleep,
    ) -> None:
        self._athena = athena_client
        self._database = database
        self._workgroup = workgroup
        self._poll = poll
        self._rows: list[dict] = []
        self._prefetched: bool = False
        self._query_ok: bool = False

    # ── prefetch ──────────────────────────────────────────────────────────────

    def prefetch(self, fleet_id: str, plan_date: str) -> None:
        """Fetch the fleet's bookings that overlap *plan_date*, in one query.

        fleet_id and plan_date are validated with ``re.fullmatch`` before any
        query; values reach Athena only as single-quoted ExecutionParameters.
        WorkGroup is pinned; no ResultConfiguration. GetQueryResults is paged to
        exhaustion via NextToken.
        """
        if not _LOCATION_ID_RE.fullmatch(str(fleet_id)):
            raise ValueError(f"refusing fleet_id of unexpected shape: {fleet_id!r}")
        if not _ISO_DATE_RE.fullmatch(str(plan_date)):
            raise ValueError(f"refusing plan_date of unexpected shape: {plan_date!r}")
        import datetime as _dt
        lookback = (_dt.date.fromisoformat(plan_date)
                    - _dt.timedelta(days=self.LOOKBACK_DAYS)).isoformat()
        query = self._QUERY_TPL.format(database=self._database)
        # Athena ExecutionParameters: string literals must be single-quoted.
        params: list[str] = [f"'{fleet_id}'", f"'{lookback}'", f"'{plan_date}'", f"'{plan_date}'"]

        resp = self._athena.start_query_execution(
            QueryString=query,
            QueryExecutionContext={"Database": self._database},
            WorkGroup=self._workgroup,
            ExecutionParameters=params,
        )
        exec_id: str = resp["QueryExecutionId"]

        # Poll for completion (no ResultConfiguration → workgroup output used).
        while True:
            state: str = self._athena.get_query_execution(
                QueryExecutionId=exec_id,
            )["QueryExecution"]["Status"]["State"]
            if state in ("SUCCEEDED", "FAILED", "CANCELLED"):
                break
            self._poll(0.5)

        self._prefetched = True
        if state != "SUCCEEDED":
            self._rows = []
            self._query_ok = False
            return

        # Page GetQueryResults to exhaustion.
        rows: list[dict] = []
        columns: list[str] | None = None
        next_token: str | None = None

        while True:
            kwargs: dict = {"QueryExecutionId": exec_id, "MaxResults": 1000}
            if next_token:
                kwargs["NextToken"] = next_token

            page = self._athena.get_query_results(**kwargs)
            rs = page.get("ResultSet", {})

            if columns is None:
                columns = [
                    c["Label"]
                    for c in rs.get("ResultSetMetadata", {}).get("ColumnInfo", [])
                ]

            for row in rs.get("Rows", []):
                data = [d.get("VarCharValue", "") for d in row.get("Data", [])]
                # Skip the header row (first row of first page in Athena results).
                if columns and data and data[0] == columns[0]:
                    continue
                if columns:
                    rows.append(dict(zip(columns, data)))

            next_token = page.get("NextToken")
            if not next_token:
                break

        self._rows = rows
        self._query_ok = True

    # ── per-VIN lookup ────────────────────────────────────────────────────────

    def bookings_for(self, vin: str, plan_date: str) -> list[dict] | None:
        """Return bookings for *vin* on *plan_date*, or ``None`` if unsettled/failed.

        A day is *unsettled* when:

        * prefetch has not been called or the query failed
        * no rows exist with ``start_at`` on *plan_date* (no request)
        * any row for *plan_date* has ``outcome == 'pending'``

        Returns a (possibly empty) list of
        ``{start_at, end_at, outcome, location_id}`` dicts when the day is
        settled.  The list is empty when the day is settled but this VIN has no
        bookings.
        """
        if not self._prefetched or not self._query_ok:
            return None

        day_rows = [
            r for r in self._rows if (r.get("start_at") or "")[:10] == plan_date
        ]
        if not day_rows:
            return None  # no request for this day → unsettled

        if any(r.get("outcome") == "pending" for r in day_rows):
            return None  # any pending → unsettled

        # Settledness is the day's own requests; the VIN's bookings are every row
        # of that VIN overlapping the day (the planner clips them to the day).
        return [
            {
                "start_at": r["start_at"],
                "end_at": r["end_at"],
                "outcome": r.get("outcome", ""),
                "location_id": r.get("location_id", ""),
            }
            for r in self._rows
            if r.get("vin") == vin
            and (r.get("start_at") or "")[:10] <= plan_date <= (r.get("end_at") or "")[:10]
        ]
