"""Cross-account Athena reader for CMS Fleet Intelligence v1.1 — ADP consumer.

Owns Athena mechanics and the CMS-specific query facades for the ADP data plane:
``fetch_cost_rows`` and ``fetch_vehicle_makes``.

Design decisions:
- No boto3 import at module scope (lazy-init pattern; matches CVX
  ``agents/tier2/adp_source.py`` which proved this approach for the same
  cross-account Athena use-case).
- ``run_query``, ``_normalise_with_header``, ``_normalise``, and the three
  exception classes are ported verbatim from the CVX tier-2 module per T2.1,
  with one deliberate minimal deviation: an optional ``execution_parameters``
  kwarg is added so fetch_cost_rows can pass positional ? binds without
  duplicating the poll + pagination logic (decisions.md F-C).
- ``_require_stage``, ``_require_provenance_envelope``, ``fetch_cost_rows``,
  and ``fetch_vehicle_makes`` are CMS-specific additions.

Injection seam (decisions.md § 2026-09-12 T1.5/T1.6):
  ``fetch_cost_rows`` accepts keyword-only ``athena_client=None`` and
  ``ddb_client=None``; ``fetch_vehicle_makes`` accepts ``athena_client=None``.
  When ``None``, clients are built lazily from environment config.  Tests pass
  ``botocore.stub.Stubber``-backed clients directly.

QueryExecutionContext (decisions.md § 2026-09-12 T2.3):
  Pass ``{"Catalog": "AwsDataCatalog"}`` only — NO ``Database`` key.
  This matches the CVX verbatim port contract and the T1.5 Stubber assertion.

vehicleId sourcing (decisions.md D2 redesign 2026-09-12):
  A single paginated DDB Scan of ``cms-{stage}-storage-vehicles`` projecting
  ``vehicleId, vin, fleetId`` builds a ``{vin: (vehicleId, fleetId)}`` map.
  This one read provides the vin allowlist for the SQL, the vin→vehicleId
  translation, AND fleetId — superseding the previous vin-index GSI Query +
  base-table BatchGetItem two-step (decisions.md D2 redesign § "One DDB read
  replaces three mechanisms").

SQL parameterisation (decisions.md D2 redesign Measurement 2):
  Athena evaluates ``ExecutionParameters`` values as SQL *expressions*, not
  opaque bindings.  Every parameter value MUST be pre-quoted as a SQL literal:
  ``"'2025-09-10'"`` not ``"2025-09-10"``.  An unquoted date is substituted as
  arithmetic and causes TYPE_MISMATCH.  Validation (vin charset, date format)
  is the injection boundary — not SQL string concatenation.

Spec: ``.kiro/specs/2026-09-10-cms-fleet-intelligence-adp-consumer/spec.md``
"""

from __future__ import annotations

import calendar
import datetime
import logging
import os
import pathlib
import re
import time
from decimal import Decimal, InvalidOperation
from typing import Any

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Defaults — match CVX tier-2 proven values (verbatim from CVX adp_source.py)
# ---------------------------------------------------------------------------

#: Maximum poll iterations before giving up.  1 s * 60 = 60 s ceiling.
_DEFAULT_MAX_POLLS: int = 60

#: Sleep between polls in seconds.
# nosemgrep: arbitrary-sleep
_DEFAULT_POLL_INTERVAL: float = 1.0

#: Default maximum rows returned across all pages before raising
#: :class:`AthenaResultTooLargeError`.  Callers may override.
_DEFAULT_MAX_ROWS: int = 100_000

# Valid ADP stage values — fail-closed validation.
_VALID_STAGES = frozenset({"staging", "prod"})

# Path to the D2 SQL fixture (T1.5 contract).
# FIX-GROUP-1 (W1) — SQL fixture packaging path
# The SQL template was previously read from
# ``pathlib.Path(__file__).parent / "tests" / "fixtures" / "adp_cost_rows.sql"``,
# but ``deployment/stacks/ui_stack.py`` builds the Lambda asset via
# ``Code.from_asset(..., exclude=["tests", ...])`` — so the deployed Lambda
# would raise ``FileNotFoundError`` on every request.  The file is now shipped
# alongside ``adp_source.py`` in the runtime module directory.
_SQL_FIXTURE = pathlib.Path(__file__).parent / "adp_cost_rows.sql"

# Validation patterns (decisions.md D2 redesign Measurement 2).
_VIN_RE = re.compile(r'^[A-Za-z0-9]{1,32}$')
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')

# Guard: total bind count ceiling. 3003 verified working; 3000 is the guard.
_MAX_BIND_COUNT: int = 3000


# ---------------------------------------------------------------------------
# Exception hierarchy (verbatim from CVX agents/tier2/adp_source.py)
# ---------------------------------------------------------------------------


class AthenaCursorError(RuntimeError):
    """Query reached a terminal failure state (FAILED or CANCELLED)."""


class AthenaTimeoutError(TimeoutError):
    """Query did not reach SUCCEEDED within the poll ceiling."""


class AthenaResultTooLargeError(ValueError):
    """Result set exceeded the ``max_rows`` ceiling.

    Raised instead of returning a truncated list so that callers cannot
    accidentally compute a finding (or an ``inputs_hash``) over an incomplete
    data set.  The error is fatal: the caller must either raise the ceiling,
    restrict the query, or accept that this component cannot be run today.
    """


# ---------------------------------------------------------------------------
# Date helper — F-G: module-level seam so tests can patch adp_source._today
# ---------------------------------------------------------------------------


def _today() -> datetime.date:
    """Return today's date.  Tests patch this symbol; no other code should."""
    return datetime.date.today()


# ---------------------------------------------------------------------------
# Core Athena mechanics — T2.1: ported verbatim from CVX adp_source.py
# Deliberate deviation from byte-identical: optional ``execution_parameters``
# kwarg added (decisions.md F-C) so fetch_cost_rows can reuse this function
# for parameterised queries without duplicating the poll + pagination logic.
# ---------------------------------------------------------------------------


def run_query(
    sql: str,
    *,
    athena_client: Any,
    workgroup: str,
    results_s3_path: str,
    max_polls: int = _DEFAULT_MAX_POLLS,
    poll_interval: float = _DEFAULT_POLL_INTERVAL,
    max_rows: int = _DEFAULT_MAX_ROWS,
    execution_parameters: list[str] | None = None,
    deadline: float | None = None,
    clock: Any = None,
) -> list[dict[str, str | None]]:
    """Execute *sql* against the Athena workgroup and return normalised rows.

    Paginates ``GetQueryResults`` via ``NextToken`` until the result set is
    exhausted.  Raises :class:`AthenaResultTooLargeError` (never silently
    truncates) when the total data-row count would exceed *max_rows*.

    Parameters
    ----------
    sql:
        The query string.
    athena_client:
        A ``boto3`` Athena client (or stub).  Injected so tests can supply a
        ``botocore.stub.Stubber``-backed client without network access.
    workgroup:
        Athena workgroup name, e.g. ``cvx-staging-analytics``.
    results_s3_path:
        S3 URI for query-result output.
    max_polls:
        Maximum number of ``get_query_execution`` calls before raising
        :class:`AthenaTimeoutError`.
    poll_interval:
        Seconds to sleep between poll attempts.
    max_rows:
        Hard ceiling on total data rows returned across all pages.  When the
        result set would exceed this value the function raises
        :class:`AthenaResultTooLargeError` instead of returning a partial list.
    execution_parameters:
        Optional list of positional ``?`` bind values forwarded to Athena's
        ``ExecutionParameters``.  When ``None`` the key is OMITTED from the
        ``start_query_execution`` call entirely (Athena rejects an empty list).
        (Deliberate deviation from CVX byte-identical — decisions.md F-C.)

    Returns
    -------
    list[dict[str, str | None]]
        One dict per **data row** (header row excluded).

    Raises
    ------
    AthenaCursorError
        Query reached FAILED or CANCELLED.
    AthenaTimeoutError
        Query did not reach SUCCEEDED within ``max_polls`` attempts.
    AthenaResultTooLargeError
        Total data rows across all pages exceeded ``max_rows``.
    """
    # --- start ---
    start_kwargs: dict[str, Any] = {
        "QueryString": sql,
        "QueryExecutionContext": {"Catalog": "AwsDataCatalog"},
        "WorkGroup": workgroup,
        "ResultConfiguration": {"OutputLocation": results_s3_path},
    }
    # F-C: omit ExecutionParameters key entirely when None — Athena rejects empty list.
    if execution_parameters is not None:
        start_kwargs["ExecutionParameters"] = execution_parameters

    # Wall-clock deadline (monotonic seconds, from ``clock``, default
    # time.monotonic). The scheduled refreshes pass one so that every query,
    # not just the decision to start a phase, is bounded by the Lambda timeout.
    # Checked before starting (no orphan query past the deadline) and before
    # each sleep; on expiry the query is stopped (best effort) and
    # AthenaTimeoutError raised. None keeps the max_polls-only behaviour.
    _clock = clock or time.monotonic
    if deadline is not None and _clock() >= deadline:
        raise AthenaTimeoutError("Athena query not started: refresh deadline already passed")

    start_resp = athena_client.start_query_execution(**start_kwargs)
    execution_id: str = start_resp["QueryExecutionId"]
    log.debug("adp_source: started query execution_id=%s workgroup=%s", execution_id, workgroup)

    # --- poll ---
    state = "UNKNOWN"
    for attempt in range(max_polls):
        if deadline is not None and _clock() + poll_interval > deadline:
            try:
                athena_client.stop_query_execution(QueryExecutionId=execution_id)
            except Exception:  # noqa: BLE001 — best effort; the timeout is the result
                pass
            raise AthenaTimeoutError(
                f"Athena query stopped at the refresh deadline (execution_id={execution_id})"
            )
        # nosemgrep: arbitrary-sleep — Athena has no boto3 waiter; bounded loop.
        time.sleep(poll_interval)
        status_resp = athena_client.get_query_execution(QueryExecutionId=execution_id)
        state = status_resp["QueryExecution"]["Status"]["State"]
        log.debug(
            "adp_source: poll attempt=%d execution_id=%s state=%s",
            attempt,
            execution_id,
            state,
        )
        if state == "SUCCEEDED":
            break
        if state in ("FAILED", "CANCELLED"):
            reason = (
                status_resp["QueryExecution"]["Status"].get("StateChangeReason") or "unknown"
            )
            raise AthenaCursorError(
                f"Athena query {state}: {reason} (execution_id={execution_id})"
            )
    else:
        try:  # don't leave the query running after we give up on it
            athena_client.stop_query_execution(QueryExecutionId=execution_id)
        except Exception:  # noqa: BLE001 — best effort
            pass
        raise AthenaTimeoutError(
            f"Athena query did not complete after {max_polls} polls "
            f"(execution_id={execution_id})"
        )

    # --- fetch (paginated) ---
    # GetQueryResults always returns the column-header as Row 0 on the FIRST
    # page only.  Subsequent pages contain data rows exclusively.
    # We extract the header once, then accumulate data rows across all pages,
    # raising AthenaResultTooLargeError if max_rows is breached rather than
    # returning a silently-truncated (and therefore wrong) result set.
    all_raw_data_rows: list[dict] = []
    header: list[str] | None = None
    next_token: str | None = None
    page_num = 0

    while True:
        kwargs: dict[str, Any] = {
            "QueryExecutionId": execution_id,
            "MaxResults": 1000,
        }
        if next_token is not None:
            kwargs["NextToken"] = next_token

        result = athena_client.get_query_results(**kwargs)
        rows = result.get("ResultSet", {}).get("Rows", [])

        if page_num == 0:
            # First page: Row 0 is the column-header; data rows start at index 1.
            if rows:
                header = [cell.get("VarCharValue", "") for cell in rows[0]["Data"]]
                data_rows_this_page = rows[1:]
            else:
                header = []
                data_rows_this_page = []
        else:
            # Subsequent pages contain data rows only — no header repetition.
            data_rows_this_page = rows

        # Check ceiling BEFORE appending so we never return a partial list.
        if len(all_raw_data_rows) + len(data_rows_this_page) > max_rows:
            raise AthenaResultTooLargeError(
                f"Athena result set exceeded max_rows={max_rows} "
                f"(execution_id={execution_id}). "
                "Restrict the query or raise max_rows; partial results are not returned."
            )

        all_raw_data_rows.extend(data_rows_this_page)
        page_num += 1

        next_token = result.get("NextToken")
        if not next_token:
            break

        log.debug(
            "adp_source: fetching page %d execution_id=%s rows_so_far=%d",
            page_num,
            execution_id,
            len(all_raw_data_rows),
        )

    log.debug(
        "adp_source: fetch complete execution_id=%s total_data_rows=%d pages=%d",
        execution_id,
        len(all_raw_data_rows),
        page_num,
    )

    # --- normalise ---
    if header is None or not all_raw_data_rows:
        return []

    return _normalise_with_header(header, all_raw_data_rows)


def _normalise_with_header(
    header: list[str],
    data_rows: list[dict],
) -> list[dict[str, str | None]]:
    """Convert a pre-extracted header + raw data rows into plain dicts.

    Used by :func:`run_query` after pagination: the header has already been
    stripped from the first page, and subsequent pages are data-rows only.
    """
    if not data_rows:
        return []

    normalised: list[dict[str, str | None]] = []
    for raw_row in data_rows:
        values: list[str | None] = [
            cell.get("VarCharValue")  # None when the cell is absent (NULL)
            for cell in raw_row["Data"]
        ]
        normalised.append(dict(zip(header, values)))

    return normalised


def _normalise(rows: list[dict]) -> list[dict[str, str | None]]:
    """Convert Athena ``ResultSet.Rows`` into plain dicts, stripping the header.

    The first row is always the column-header in Athena ``GetQueryResults``.
    Data rows start at index 1.  Returns an empty list when there are no data
    rows (i.e. ``len(rows) < 2``).

    .. note::
        This function is used directly by the unit tests for the
        ``_normalise`` contract.  :func:`run_query` uses
        :func:`_normalise_with_header` internally after pagination, which
        avoids re-reading the header on each page.
    """
    if len(rows) < 1:
        return []

    header: list[str] = [
        cell.get("VarCharValue", "") for cell in rows[0]["Data"]
    ]
    data_rows = rows[1:]

    if not data_rows:
        return []

    return _normalise_with_header(header, data_rows)


# ---------------------------------------------------------------------------
# Environment validators — T2.2
# ---------------------------------------------------------------------------


def _require_stage() -> str:
    """Read and validate ``ADP_STAGE`` from the environment.

    Valid values: ``{"staging", "prod"}``.  Raises ``ValueError`` when unset
    or invalid.  Fail-closed; no default fallback.
    """
    value = os.environ.get("ADP_STAGE")
    if value is None:
        raise ValueError(
            "ADP_STAGE environment variable is not set. "
            f"Valid values: {sorted(_VALID_STAGES)}"
        )
    if value not in _VALID_STAGES:
        raise ValueError(
            f"ADP_STAGE={value!r} is not a valid stage. "
            f"Valid values: {sorted(_VALID_STAGES)}"
        )
    return value


def _require_provenance_envelope() -> str:
    """Read and validate ``ADP_DATA_PROVENANCE`` from the environment.

    Delegates to ``services.fleet_intelligence.provenance.validate_provenance``.
    Raises ``ValueError`` when unset or invalid.  Fail-closed; no default fallback.
    """
    try:  # repo-root import (tests); flat import inside the Lambda asset
        from services.fleet_intelligence.provenance import validate_provenance
    except ModuleNotFoundError:  # pragma: no cover - Lambda runtime path
        from provenance import validate_provenance  # type: ignore

    value = os.environ.get("ADP_DATA_PROVENANCE")
    if value is None:
        raise ValueError(
            "ADP_DATA_PROVENANCE environment variable is not set. "
            "There is no default — callers must always supply an explicit provenance."
        )
    return validate_provenance(value)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _safe_float(value: str | None, *, column: str = "") -> float:
    """Cast a string cost-amount value to float; raises on NULL or empty.

    G6-D3: a NULL cost amount is a refused row (raise), never 0.
    Logs carry the exception type only — no vehicle id, VIN or value.
    Use ``_nullable_float`` for nullable numerics like cost_per_mile or ratios.
    """
    if value is None or value == "":
        raise ValueError(
            f"adp_source: NULL cost amount in column {column!r}"
        )
    try:
        return float(Decimal(value))
    except (InvalidOperation, ValueError):
        raise ValueError(
            f"adp_source: malformed cost amount in column {column!r}"
        )


def _nullable_float(value: str | None) -> float | None:
    """Cast a string to float, returning None for NULL or empty values.

    Use for nullable numerics such as cost_per_mile, ratios, and medians
    (G6-D3: 'cost_per_mile NULL stays None'; ratios that are NULL stay None).
    """
    if value is None or value == "":
        return None
    try:
        return float(Decimal(value))
    except (InvalidOperation, ValueError):
        return None


def _nullable_int(value: str | None) -> int | None:
    """Cast a string to int, returning None for NULL or empty."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def _window_start_date(today: datetime.date, window_months: int) -> datetime.date:
    """Compute the window start date by subtracting ``window_months`` months.

    F-F: uses stdlib ``calendar.monthrange`` for day-clamping (replaces dateutil).
    Preserves relativedelta semantics: for today=2026-09-10, window_months=12 the
    result is exactly 2025-09-10; for today=2026-03-31, window_months=1 the result
    is 2026-02-28 (end-of-month clamping).
    """
    year = today.year
    month = today.month - window_months
    while month <= 0:
        month += 12
        year -= 1
    while month > 12:
        month -= 12
        year += 1
    max_day = calendar.monthrange(year, month)[1]
    day = min(today.day, max_day)
    return datetime.date(year, month, day)


def _quote_sql_literal(value: str) -> str:
    """Wrap *value* as a SQL string literal, escaping embedded single quotes.

    Athena's ExecutionParameters are substituted as SQL expressions
    (decisions.md D2 redesign Measurement 2).  A bare value like ``2025-09-10``
    is parsed as arithmetic; only ``'2025-09-10'`` is a date string.

    Security note: validation (``_validate_vin`` / ``_validate_date``) is the
    injection boundary.  This function solely adds the surrounding quotes and
    escapes any literal single-quote in the value by doubling it (standard SQL).
    """
    escaped = value.replace("'", "''")
    return f"'{escaped}'"


def _validate_date(value: str) -> str:
    """Validate a date string matches ``YYYY-MM-DD``; raise ``ValueError`` otherwise."""
    if not _DATE_RE.match(value):
        raise ValueError(
            f"Invalid date parameter for Athena bind: {value!r}. "
            "Expected format YYYY-MM-DD (e.g. '2025-09-10')."
        )
    return value


def _validate_vin(value: str) -> str:
    """Validate a VIN/vin string matches ``^[A-Za-z0-9]{1,32}$``; raise ``ValueError`` otherwise."""
    if not _VIN_RE.match(value):
        raise ValueError(
            f"Invalid vin value for Athena bind: {value!r}. "
            "VINs must match ^[A-Za-z0-9]{1,32}$ (alphanumeric, 1-32 chars)."
        )
    return value


def _poll_budget(max_polls: int | None) -> dict[str, Any]:
    """``run_query`` kwargs for a caller's poll budget (None keeps its default)."""
    return {} if max_polls is None else {"max_polls": max_polls}


def _run_chunks(
    run_one: Any, chunks: list[Any], workers: int, slots: Any = None,
) -> list[Any]:
    """``run_one(chunk)`` for every chunk, results in chunk order.

    ``workers`` > 1 runs the chunks concurrently (issue
    2026-10-06-fi-lifecycle-cache-fleet-scale: at 4,250 vehicles a read is five
    cost queries, and run one after another each one paid the Athena queue again,
    so a refresh took up to 605 s and timed out). They share the caller's Athena
    client, which is thread-safe. ``slots`` is an optional semaphore the caller
    shares across its reads, so the number of its queries in Athena at once is
    bounded whatever the worker count.

    Every chunk runs to its end (the caller's deadline bounds each query) before
    the first failure, in chunk order, is raised, so a failed read returns no
    rows. Each failure is logged with its exception type, because only the first
    one reaches the caller.
    """
    if slots is not None:
        inner = run_one

        def run_one(chunk: Any) -> Any:  # noqa: F811 — wraps the caller's function
            with slots:
                return inner(chunk)

    if workers <= 1 or len(chunks) <= 1:
        return [run_one(chunk) for chunk in chunks]
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

    with ThreadPoolExecutor(max_workers=min(workers, len(chunks))) as pool:
        futures = [pool.submit(run_one, chunk) for chunk in chunks]
    results: list[Any] = []
    failure: BaseException | None = None
    for index_, future in enumerate(futures):
        try:
            results.append(future.result())
        except BaseException as exc:  # noqa: BLE001 — the first is raised below
            # Type only: an Athena message can echo query literals.
            log.error("adp_source: chunk %d of %d failed: %s",
                      index_, len(futures), type(exc).__name__)
            if failure is None:
                failure = exc
    if failure is not None:
        raise failure
    return results


def _scan_vehicles_table(
    ddb_client: Any,
    vehicles_table: str,
) -> dict[str, tuple[str, str]]:
    """Paginated full-table Scan of the vehicles DDB table.

    Returns ``{vin: (vehicleId, fleetId)}`` for every item that has all three
    attributes.  Items missing any of the three are silently skipped (they are
    not CMS-enrolled vehicles).

    This single read replaces the previous vin-index GSI Query + base-table
    BatchGetItem two-step.  The vehicles table is small (69 items on staging)
    so a Scan is appropriate and is the established pattern from v1's
    ``_vehicle_makes()`` which also scans this table.

    decisions.md D2 redesign § "One DDB read replaces three mechanisms".
    """
    vin_map: dict[str, tuple[str, str]] = {}
    kwargs: dict[str, Any] = {
        "TableName": vehicles_table,
        "ProjectionExpression": "vehicleId, vin, fleetId",
    }
    while True:
        resp = ddb_client.scan(**kwargs)
        for item in resp.get("Items", []):
            vin_val = item.get("vin", {}).get("S", "")
            vid_val = item.get("vehicleId", {}).get("S", "")
            fid_val = item.get("fleetId", {}).get("S", "")
            if vin_val and vid_val:
                vin_map[vin_val] = (vid_val, fid_val)
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key
    return vin_map


# ---------------------------------------------------------------------------
# CMS-specific query facades — T2.3
# ---------------------------------------------------------------------------


def fetch_cost_rows(
    vehicle_ids: list[str] | None,
    window_months: int,
    *,
    fleet_id: str | None = None,
    athena_client: Any = None,
    ddb_client: Any = None,
    poll_interval: float = _DEFAULT_POLL_INTERVAL,
    makes_map: dict[str, str] | None = None,
    deadline: float | None = None,
    clock: Any = None,
    max_polls: int | None = None,
    chunk_workers: int = 1,
    query_slots: Any = None,
) -> list[dict]:
    """Fetch per-vehicle cost rows from ADP for the given rolling window.

    Reads ``ADP_STAGE``, ``ADP_REGION``, ``ATHENA_WORKGROUP``,
    ``ATHENA_OUTPUT_LOC``, ``ADP_DATA_PROVENANCE``, ``VEHICLES_TABLE_NAME``
    from the environment.  Fails closed on any missing variable.

    Parameters
    ----------
    vehicle_ids:
        Optional allowlist of CMS vehicleIds.  ``None`` means no filter.
        When not ``None``, rows whose translated vehicleId is not in this list
        are excluded from the output (decisions.md F-B / D10).
    fleet_id:
        Optional fleet scope (T6.3).  ``None`` means no filter — the
        portal-wide view.  When set, only vehicles whose ``fleetId`` in the
        vehicles table equals this value are read.

        **The key is a fleetId** — not a vin and not a vehicleId.  Those three
        namespaces are distinct (vehicleId and vin were separate before the 2026-10
        migration — now equal; fleetId is an independent identifier like
        ``flt-meridian-range-001``) and conflating them yields an empty result that
        reads like "no vehicles in this fleet" rather than an error.
        ``vehicle_ids`` above is the vehicleId allowlist; this is not it.

        Membership is taken from the vehicles table, which is the same
        authority this function already uses for vin→vehicleId translation and
        for the ``fleetId`` it stamps on every returned row.  It is
        deliberately NOT read from ``cms-{stage}-storage-fleet-enrollment``
        (a second authority that currently holds duplicate rows for three
        vehicles) nor from a denormalised allowlist on the fleets table (a
        third).  See decisions.md 2026-09-13 "Group 6 amended".

        An unknown ``fleet_id`` narrows to zero vins and returns ``[]``
        without calling Athena.  That is the correct answer, not a fallback:
        there is no branch that turns an unrecognised fleet back into an
        unfiltered read.
    window_months:
        Rolling window size in months, counted back from today.
    athena_client:
        Optional injected boto3 Athena client.  Lazy-built when ``None``.
    ddb_client:
        Optional injected boto3 DynamoDB client.  Lazy-built when ``None``.
    poll_interval:
        Seconds between Athena poll attempts (forwarded to run_query).
        Production default 1.0; tests pass 0 to avoid sleeping.
    makes_map:
        Optional ``{vin: make}`` dict pre-fetched by a prior call (e.g. from
        a wider-window call on the same vehicles). When supplied, the
        ``fetch_vehicle_makes`` Athena query is skipped, saving one round-trip.
        Useful when the caller already has makes from a wider window and only
        needs cost rows for a narrower window for the same vehicle set.
    max_polls:
        Poll budget per query (``run_query``'s default when None). The scheduled
        refresh passes one large enough that only its ``deadline`` ends a query
        that is waiting in the Athena queue.
    chunk_workers:
        How many VIN chunks query at once (default 1, one after another). The
        rows are the same and in the same order either way.
    query_slots:
        Optional semaphore bounding how many queries this caller has in Athena
        at once, shared across its reads (the scheduled refresh passes one).

    Returns
    -------
    list[dict]
        Each dict has exactly 8 keys:
        ``{vehicleId, yearMonth, maintenanceCost, fuelCost, totalMiles,
        provenance, make, fleetId}``.
        Rows whose ADP vin has no CMS vehicleId are dropped (F-A / F-B).
    """
    # --- env ---
    stage = _require_stage()
    region = os.environ["ADP_REGION"]
    workgroup = os.environ["ATHENA_WORKGROUP"]
    output_loc = os.environ["ATHENA_OUTPUT_LOC"]
    vehicles_table = os.environ["VEHICLES_TABLE_NAME"]
    provenance = _require_provenance_envelope()

    # --- lazy client build ---
    if athena_client is None:
        import boto3
        athena_client = boto3.client("athena", region_name=region)

    if ddb_client is None:
        import boto3
        ddb_client = boto3.client("dynamodb")

    # --- Single DDB Scan: vin → (vehicleId, fleetId) map ---
    # decisions.md D2 redesign § "One DDB read replaces three mechanisms"
    vin_map = _scan_vehicles_table(ddb_client, vehicles_table)

    # --- Build vin allowlist ---
    # Two independent narrowings, both applied against the single vin_map read.
    # A vin must satisfy BOTH to reach the SQL: vehicle_ids is a vehicleId
    # allowlist (F-B / D10), fleet_id is a fleet scope (T6.3).  Each is
    # None-means-no-filter; neither has a value that means "no filter" other
    # than None, so an unknown fleet or an empty allowlist narrows to zero and
    # short-circuits below rather than widening back to everything.
    #
    # The vehicleId set is hoisted out of the comprehension deliberately:
    # vin_map can carry the whole vehicles table, so rebuilding the set per
    # row would be O(n*m).
    allowlist_vids = None if vehicle_ids is None else set(vehicle_ids)
    allowed_vins = [
        vin
        for vin, (vid, fid) in vin_map.items()
        if (allowlist_vids is None or vid in allowlist_vids)
        and (fleet_id is None or fid == fleet_id)
    ]

    # If no vins qualify, return immediately without calling Athena.
    if not allowed_vins:
        return []

    # --- Validate vins and build pre-quoted vin literals ---
    # Validation is the injection boundary (decisions.md D2 Measurement 2).
    quoted_vins: list[str] = []
    for vin in allowed_vins:
        _validate_vin(vin)
        quoted_vins.append(_quote_sql_literal(vin))

    # --- Validate and pre-quote the date parameter ---
    today = _today()
    window_start_date = _window_start_date(today, window_months)
    window_start_str = window_start_date.isoformat()
    _validate_date(window_start_str)
    quoted_date = _quote_sql_literal(window_start_str)

    # --- One query per chunk of vins ---
    # Each query binds per CTE [date, vin_1, ..., vin_n] × 3 (maint, energy,
    # charge): 3 * (1 + n) binds, kept within _MAX_BIND_COUNT by chunking, so
    # n ≤ 999 per query. It used to send every vin in one query and raise above
    # 999 (issues/2026-10-05-fi-bind-limit-above-999-vehicles). Every row is
    # keyed by one vin, so the chunks' rows don't overlap and simply concatenate.
    # Chunks run one after another, or `chunk_workers` at a time, under the same deadline.
    chunk_size = _MAX_BIND_COUNT // 3 - 1
    sql_template = _SQL_FIXTURE.read_text()

    def _cost_chunk(chunk: list[str]) -> list[dict[str, str | None]]:
        execution_parameters = (
            [quoted_date] + chunk +   # maint CTE
            [quoted_date] + chunk +   # energy CTE
            [quoted_date] + chunk     # charge CTE
        )
        if len(execution_parameters) > _MAX_BIND_COUNT:  # unreachable by construction
            raise ValueError(
                f"Athena bind count {len(execution_parameters)} exceeds guard limit "
                f"{_MAX_BIND_COUNT}."
            )

        # --- SQL: str.replace for {stage} and {vin_list} ---
        vin_placeholders = ", ".join(["?"] * len(chunk))
        sql = sql_template.replace("{stage}", stage).replace("{vin_list}", vin_placeholders)

        # --- run_query (F-C: call run_query, do NOT duplicate poll + pagination) ---
        return run_query(
            sql,
            athena_client=athena_client,
            workgroup=workgroup,
            results_s3_path=output_loc,
            poll_interval=poll_interval,
            execution_parameters=execution_parameters,
            deadline=deadline,
            clock=clock,
            **_poll_budget(max_polls),
        )

    athena_rows: list[dict[str, str | None]] = []
    chunks = [quoted_vins[i:i + chunk_size] for i in range(0, len(quoted_vins), chunk_size)]
    for chunk_rows in _run_chunks(_cost_chunk, chunks, chunk_workers, query_slots):
        athena_rows.extend(chunk_rows)

    if not athena_rows:
        return []

    # --- make enrichment via fetch_vehicle_makes (skipped when makes_map is provided) ---
    # One lookup per distinct vin (a vin has a row per month), in chunks that stay
    # within fetch_vehicle_makes' own bind guard.
    vins_in_result = list(dict.fromkeys(row["vin"] for row in athena_rows if row.get("vin")))
    if makes_map is not None:
        # Caller supplied a pre-fetched makes_map; skip the Athena round-trip.
        makes_map_by_vin = makes_map
    else:
        makes_map_by_vin = {}
        make_chunks = [
            vins_in_result[i:i + _MAX_BIND_COUNT]
            for i in range(0, len(vins_in_result), _MAX_BIND_COUNT)
        ]
        for chunk_makes in _run_chunks(
            lambda chunk: fetch_vehicle_makes(
                chunk,
                athena_client=athena_client,
                poll_interval=poll_interval,
                deadline=deadline,
                clock=clock,
                max_polls=max_polls,
            ),
            make_chunks,
            chunk_workers,
            query_slots,
        ):
            makes_map_by_vin.update(chunk_makes)

    # --- assemble output rows with exact 8-key shape ---
    output: list[dict] = []
    for row in athena_rows:
        vin = row.get("vin", "")
        if not vin:
            continue
        entry = vin_map.get(vin)
        if entry is None:
            # Drop rows whose vin has no CMS vehicleId (F-A / F-B).
            continue
        vid, fid = entry
        # Re-apply both narrowings on the way out (F-B / D10 for vehicle_ids,
        # T6.3 for fleet_id).  Athena was only asked for vins that already
        # passed both, so this is defence in depth against a vin_map that
        # changed under a retry rather than a live filter — but a row escaping
        # the fleet scope is a cross-tenant leak, so it is worth the two
        # comparisons.  Reuses the hoisted set; does not rebuild it per row.
        if allowlist_vids is not None and vid not in allowlist_vids:
            continue
        if fleet_id is not None and fid != fleet_id:
            continue
        output.append(
            {
                "vehicleId": vid,
                "yearMonth": row.get("year_month", ""),
                "maintenanceCost": _safe_float(
                    row.get("maintenance_cost"), column="maintenance_cost"
                ),
                "fuelCost": _safe_float(
                    row.get("fuel_cost"), column="fuel_cost"
                ),
                "totalMiles": _safe_float(
                    row.get("total_miles"), column="total_miles"
                ),
                "provenance": provenance,
                "make": makes_map_by_vin.get(vin, "Unknown"),
                "fleetId": fid,
            }
        )

    return output


def fetch_vehicle_makes(
    vehicle_ids: list[str],
    *,
    athena_client: Any = None,
    poll_interval: float = _DEFAULT_POLL_INTERVAL,
    deadline: float | None = None,
    clock: Any = None,
    max_polls: int | None = None,
) -> dict[str, str]:
    """Fetch ``{vin: make}`` from ``adp_{stage}_vehicle_identity``.

    Uses Athena parametrised query (``ExecutionParameters`` positional binds,
    pre-quoted as SQL literals — never SQL concatenation).

    Parameters
    ----------
    vehicle_ids:
        List of vin values to look up in ADP's vehicle_identity table.
    athena_client:
        Optional injected boto3 Athena client.  Lazy-built when ``None``.
    poll_interval:
        Seconds between Athena poll attempts (forwarded to run_query).
    """
    if not vehicle_ids:
        return {}

    stage = _require_stage()
    region = os.environ["ADP_REGION"]
    workgroup = os.environ["ATHENA_WORKGROUP"]
    output_loc = os.environ["ATHENA_OUTPUT_LOC"]

    if athena_client is None:
        import boto3
        athena_client = boto3.client("athena", region_name=region)

    # Validate and pre-quote each vin as a SQL literal.
    quoted_vins: list[str] = []
    for vin in vehicle_ids:
        _validate_vin(vin)
        quoted_vins.append(_quote_sql_literal(vin))

    # Review S1: mirror fetch_cost_rows' bind guard. In practice this list is bounded
    # by the cost query's result set, so at demo scale it is unreachable — but the
    # bound is incidental, not designed, and a silent breach here would surface as an
    # opaque Athena error rather than a named one.
    if len(quoted_vins) > _MAX_BIND_COUNT:
        raise ValueError(
            f"Athena bind count {len(quoted_vins)} exceeds guard limit "
            f"{_MAX_BIND_COUNT} in fetch_vehicle_makes. "
            "Chunk the vin list or raise _MAX_BIND_COUNT (3003 verified working)."
        )

    placeholders = ", ".join(["?"] * len(vehicle_ids))
    sql = (
        f"SELECT vin, make "
        f"FROM adp_{stage}_vehicle_identity.vehicle_identity "
        f"WHERE vin IN ({placeholders})"
    )

    make_rows = run_query(
        sql,
        athena_client=athena_client,
        workgroup=workgroup,
        results_s3_path=output_loc,
        poll_interval=poll_interval,
        execution_parameters=quoted_vins,
        deadline=deadline,
        clock=clock,
        **_poll_budget(max_polls),
    )

    result_map: dict[str, str] = {}
    for row in make_rows:
        vin_val = row.get("vin", "")
        make_val = row.get("make") or "Unknown"
        if vin_val:
            result_map[vin_val] = make_val

    return {vid: result_map.get(vid, "Unknown") for vid in vehicle_ids}



# ---------------------------------------------------------------------------
# Tire health query facade — T2.2
# ---------------------------------------------------------------------------

# Rolling window for the tire-health date-partition prune.
# 90 days covers all realistic "latest snapshot" data while bounding the scan.
_TIRE_HEALTH_WINDOW_DAYS: int = 90


def fetch_tire_health(
    vehicle_ids: list[str] | None = None,
    *,
    fleet_id: str | None = None,
    athena_client: Any = None,
    ddb_client: Any = None,
    poll_interval: float = _DEFAULT_POLL_INTERVAL,
    deadline: float | None = None,
    clock: Any = None,
    max_polls: int | None = None,
    chunk_workers: int = 1,
    query_slots: Any = None,
) -> list[dict]:
    """Fetch per-vehicle tire-health rows from ADP's tire_health product table.

    Returns the **latest reading per (vin, tire_position)** and aggregates
    into one row per vehicle with all four positions nested.

    Reads ``ADP_STAGE``, ``ADP_REGION``, ``ATHENA_WORKGROUP``,
    ``ATHENA_OUTPUT_LOC``, ``ADP_DATA_PROVENANCE``, ``VEHICLES_TABLE_NAME``
    from the environment.  Fails closed on any missing variable.

    Parameters
    ----------
    vehicle_ids:
        Optional allowlist of CMS vehicleIds.  ``None`` means no filter.
        When not ``None``, rows whose translated vehicleId is not in this list
        are excluded from the output.
    fleet_id:
        Optional fleet scope.  ``None`` means no filter.  When set, only
        vehicles whose ``fleetId`` in the vehicles table equals this value are
        queried.

        **The key is a fleetId** — not a vin and not a vehicleId.  Those three
        namespaces are distinct (vehicleId and vin were separate before the 2026-10
        migration — now equal; fleetId is an independent identifier like
        ``flt-meridian-range-001``) and conflating them yields an empty result that
        reads like "no vehicles in this fleet" rather than an error.

        An unknown ``fleet_id`` narrows to zero vins and returns ``[]``
        without calling Athena (mirrors ``fetch_cost_rows`` guard).
    athena_client:
        Optional injected boto3 Athena client.  Lazy-built when ``None``.
    ddb_client:
        Optional injected boto3 DynamoDB client.  Lazy-built when ``None``.
    poll_interval:
        Seconds between Athena poll attempts.  Production default 1.0; tests
        pass 0 to avoid sleeping.

    Returns
    -------
    list[dict]
        One dict per vehicle with keys:
        ``{vehicleId, vin, positions, latestReading, provenance}``
        where ``positions`` is a list of dicts, each with:
        ``{position, treadDepthMm, wearCategory, needsReplacement}``.

    Design pins (spec §D2, §D6, tech.md §T1.1):
    - Table: ``adp_{stage}_tire_health.tire_health`` (per-product database).
    - Latest-snapshot via ``row_number() OVER (PARTITION BY vin, tire_position
      ORDER BY event_time DESC)``.
    - All bind values pre-quoted as SQL literals (D2-redesign discipline).
    - ``ADP_DATA_PROVENANCE`` unset → raises ``ValueError`` (D6 fail-closed).
    - NextToken pagination followed to completion (CVX Tier 2 defect class pin).
    """
    # --- env (fail-closed on missing) ---
    stage = _require_stage()
    region = os.environ["ADP_REGION"]
    workgroup = os.environ["ATHENA_WORKGROUP"]
    output_loc = os.environ["ATHENA_OUTPUT_LOC"]
    vehicles_table = os.environ["VEHICLES_TABLE_NAME"]
    # D6: _require_provenance_envelope reads ADP_DATA_PROVENANCE with NO default.
    # It raises ValueError when unset — deliberately before any client construction.
    provenance = _require_provenance_envelope()

    # --- lazy client build ---
    if athena_client is None:
        import boto3 as _boto3
        athena_client = _boto3.client("athena", region_name=region)

    if ddb_client is None:
        import boto3 as _boto3
        ddb_client = _boto3.client("dynamodb")

    # --- Single DDB Scan: vin → (vehicleId, fleetId) map ---
    # Mirrors fetch_cost_rows' D2-redesign one-read pattern.
    vin_map = _scan_vehicles_table(ddb_client, vehicles_table)

    # --- Build vin allowlist from both narrowings ---
    # vehicle_ids is a vehicleId allowlist; fleet_id is a fleetId filter.
    # Both are None-means-no-filter.  An unrecognised fleet_id narrows to zero
    # and short-circuits below — does NOT fall back to an unfiltered read.
    allowlist_vids = None if vehicle_ids is None else set(vehicle_ids)
    allowed_vins = [
        vin
        for vin, (vid, fid) in vin_map.items()
        if (allowlist_vids is None or vid in allowlist_vids)
        and (fleet_id is None or fid == fleet_id)
    ]

    # If no vins qualify, return immediately without calling Athena.
    if not allowed_vins:
        return []

    # --- Validate vins and build pre-quoted vin literals ---
    # Validation is the injection boundary (D2 Measurement 2).
    quoted_vins: list[str] = []
    for vin in allowed_vins:
        _validate_vin(vin)
        quoted_vins.append(_quote_sql_literal(vin))

    # --- Date-partition prune: last _TIRE_HEALTH_WINDOW_DAYS days ---
    today = _today()
    window_start = today - datetime.timedelta(days=_TIRE_HEALTH_WINDOW_DAYS)
    window_start_str = window_start.isoformat()
    today_str = today.isoformat()
    _validate_date(window_start_str)
    _validate_date(today_str)
    quoted_start_date = _quote_sql_literal(window_start_str)
    quoted_end_date = _quote_sql_literal(today_str)

    # --- One query per chunk of vins ---
    # Binds: start_date, end_date, then one per vin, kept within _MAX_BIND_COUNT
    # by chunking (≤ 2,998 vins per query); it used to send every vin in one
    # query and raise above 2,998 (issues/2026-10-05-fi-bind-limit-above-999-vehicles).
    # The latest-reading window is per (vin, tire_position), so chunking by vin
    # doesn't change any row. Chunks run one after another, or `chunk_workers` at a
    # time, under the same deadline.
    chunk_size = _MAX_BIND_COUNT - 2

    def _tire_chunk(chunk: list[str]) -> list[dict[str, str | None]]:
        # ExecutionParameters order: start_date, end_date, vin_1, …, vin_n
        execution_parameters = [quoted_start_date, quoted_end_date] + chunk
        if len(execution_parameters) > _MAX_BIND_COUNT:  # unreachable by construction
            raise ValueError(
                f"Athena bind count {len(execution_parameters)} exceeds guard limit "
                f"{_MAX_BIND_COUNT}."
            )

        # --- SQL: latest snapshot per (vin, tire_position) ---
        # Table: adp_{stage}_tire_health.tire_health  (per-product database, T1.1).
        vin_placeholders = ", ".join(["?"] * len(chunk))
        sql = (
            "WITH ranked AS ("
            "  SELECT vin, tire_position, tread_depth_mm, wear_category,"
            "         needs_replacement, event_time,"
            "         row_number() OVER ("
            "           PARTITION BY vin, tire_position"
            "           ORDER BY event_time DESC"
            "         ) AS rn"
            f" FROM adp_{stage}_tire_health.tire_health"
            "  WHERE event_date >= CAST(? AS DATE)"
            "    AND event_date <= CAST(? AS DATE)"
            f"   AND vin IN ({vin_placeholders})"
            ")"
            " SELECT vin, tire_position, tread_depth_mm, wear_category,"
            "        needs_replacement, event_time"
            " FROM ranked WHERE rn = 1"
        )

        # --- run_query handles: start, poll, paginate via NextToken ---
        return run_query(
            sql,
            athena_client=athena_client,
            workgroup=workgroup,
            results_s3_path=output_loc,
            poll_interval=poll_interval,
            execution_parameters=execution_parameters,
            deadline=deadline,
            clock=clock,
            **_poll_budget(max_polls),
        )

    athena_rows: list[dict[str, str | None]] = []
    chunks = [quoted_vins[i:i + chunk_size] for i in range(0, len(quoted_vins), chunk_size)]
    for chunk_rows in _run_chunks(_tire_chunk, chunks, chunk_workers, query_slots):
        athena_rows.extend(chunk_rows)

    if not athena_rows:
        return []

    # --- Aggregate: per-vehicle accumulator ---
    # Build {vin: {positions: [], latestReading: str}} then map to vehicleId.
    veh_positions: dict[str, list[dict]] = {}   # vin → [position_dicts]
    veh_latest: dict[str, str] = {}             # vin → max(event_time)

    for row in athena_rows:
        vin = row.get("vin", "")
        if not vin:
            continue
        # Only include vins that map to a CMS vehicleId (F-A / F-B)
        if vin not in vin_map:
            continue
        vid, fid = vin_map[vin]
        # Defence-in-depth re-apply both narrowings on the way out
        if allowlist_vids is not None and vid not in allowlist_vids:
            continue
        if fleet_id is not None and fid != fleet_id:
            continue

        position = row.get("tire_position", "")
        tread_raw = row.get("tread_depth_mm")
        wear_cat = row.get("wear_category") or ""
        needs_repl_raw = row.get("needs_replacement")
        event_time = row.get("event_time") or ""

        tread_mm = _safe_float(tread_raw, column="tread_depth_mm")
        needs_repl = (
            needs_repl_raw.lower() == "true"
            if isinstance(needs_repl_raw, str)
            else bool(needs_repl_raw)
        )

        if vin not in veh_positions:
            veh_positions[vin] = []
        veh_positions[vin].append(
            {
                "position": position,
                "treadDepthMm": tread_mm,
                "wearCategory": wear_cat,
                "needsReplacement": needs_repl,
            }
        )
        # Track the most recent event_time across all positions for this vin
        if event_time > veh_latest.get(vin, ""):
            veh_latest[vin] = event_time

    # --- Assemble output list (one dict per vehicle) ---
    output: list[dict] = []
    for vin, positions in veh_positions.items():
        entry = vin_map.get(vin)
        if entry is None:
            continue
        vid, _fid = entry
        output.append(
            {
                "vehicleId": vid,
                "vin": vin,
                "positions": positions,
                "latestReading": veh_latest.get(vin, ""),
                "provenance": provenance,
            }
        )

    return output



# ---------------------------------------------------------------------------
# Group 6 cost views — fetch_vehicle_cost_monthly and
# fetch_vehicle_cost_outliers (task 6.1).
#
# Design: G6-D3.  No VIN IN-list; rows are narrowed in Python by the
# _scan_vehicles_table map.  One query per view.
# ---------------------------------------------------------------------------

# Maximum rows for the monthly view (4,250 vehicles × 60 months leaves
# plenty of head-room; the table has ~51,000 rows at demo scale).
_COST_MONTHLY_MAX_ROWS: int = 250_000

# Maximum rows for the outlier view (one row per outlier vehicle per run;
# 4,250 vehicles is the worst case).
_COST_OUTLIER_MAX_ROWS: int = 10_000


def fetch_vehicle_cost_monthly(
    fleet_id: str | None,
    *,
    window_months: int = 12,
    athena_client: Any = None,
    ddb_client: Any = None,
    poll_interval: float = _DEFAULT_POLL_INTERVAL,
    deadline: float | None = None,
    clock: Any = None,
) -> list[dict]:
    """Read ``adp_{stage}_fleet_cost.vehicle_cost_monthly`` for the rolling window.

    G6-D3: one query, no VIN IN-list.  Rows are narrowed in Python by the
    ``_scan_vehicles_table`` map (vin→(vehicleId, fleetId)).  An unknown
    ``fleet_id`` returns ``[]`` without calling Athena.

    Returns snake_case rows with keys:
        vin, vehicle_id, fleet_id, year_month, make, model,
        energy_cost, maintenance_cost, lease_cost, insurance_cost,
        total_cost, cost_per_mile (float|None), miles, provenance

    ``model`` is the view's own column (from ``dimensions.vins``), "Unknown"
    when ADP has none, like ``make`` (issues/2026-10-28-cpm-by-oem-shows-one-bar/).
    """
    stage = _require_stage()
    region = os.environ["ADP_REGION"]
    workgroup = os.environ["ATHENA_WORKGROUP"]
    output_loc = os.environ["ATHENA_OUTPUT_LOC"]
    vehicles_table = os.environ["VEHICLES_TABLE_NAME"]
    provenance = _require_provenance_envelope()

    if athena_client is None:
        import boto3
        athena_client = boto3.client("athena", region_name=region)
    if ddb_client is None:
        import boto3
        ddb_client = boto3.client("dynamodb")

    vin_map = _scan_vehicles_table(ddb_client, vehicles_table)

    # fleet_id narrowing — empty result returns [] without Athena call.
    if fleet_id is not None:
        allowed_vins = {vin for vin, (_vid, fid) in vin_map.items() if fid == fleet_id}
        if not allowed_vins:
            return []
    else:
        allowed_vins = None  # portal-wide: no pre-filter

    today = _today()
    start_month = _window_start_date(today, window_months).strftime("%Y-%m")
    _validate_date(start_month + "-01")
    quoted_start_month = _quote_sql_literal(start_month)

    sql = (
        f"SELECT m.vin, m.year_month,"
        f" m.energy_cost, m.maintenance_cost, m.lease_cost, m.insurance_cost,"
        f" m.total_cost, m.cost_per_mile, m.miles,"
        f" COALESCE(v.make, 'Unknown') AS make,"
        f" COALESCE(m.model, 'Unknown') AS model"
        f" FROM adp_{stage}_fleet_cost.vehicle_cost_monthly m"
        f" LEFT JOIN adp_{stage}_dimensions.vins v ON m.vin = v.vin"
        f" WHERE m.year_month >= {quoted_start_month}"
    )
    # ADP columns (ADP main 26a93d69 vehicle_cost_monthly.sql final SELECT):
    # vin, year_month, fleet_id, model, model_year, miles,
    # energy_cost, maintenance_cost, lease_cost, insurance_cost,
    # total_cost, cost_per_mile
    # Plus joined: make (from dimensions.vins). model is the view's own column.
    # No provenance column — the view carries none (G6-D3).

    raw_rows = run_query(
        sql,
        athena_client=athena_client,
        workgroup=workgroup,
        results_s3_path=output_loc,
        poll_interval=poll_interval,
        max_rows=_COST_MONTHLY_MAX_ROWS,
        deadline=deadline,
        clock=clock,
    )

    output: list[dict] = []
    for row in raw_rows:
        vin = row.get("vin") or ""
        if not vin:
            continue
        entry = vin_map.get(vin)
        if entry is None:
            continue
        vid, fid = entry
        # Output fleet filter (defence in depth).
        if fleet_id is not None and fid != fleet_id:
            continue

        # cost_per_mile: NULL → None (not 0.0); the view sets it NULL when
        # miles < min_miles (300).  G6-D3: "a NULL cost amount is a refused
        # row (raise), never 0" — that rule applies to cost amounts, not to
        # cost_per_mile, which legitimately carries NULL.
        cpm_raw = row.get("cost_per_mile")
        cost_per_mile: float | None = _nullable_float(cpm_raw)

        # provenance: the view carries none (G6-D3); if a future view version
        # adds it, refuse any value other than absent/empty/'generated'.
        row_provenance = row.get("provenance")
        if row_provenance not in (None, "", "generated"):
            log.warning("adp_source: refusing monthly row: UnexpectedProvenance")
            raise ValueError("adp_source: unexpected provenance in monthly row")

        try:
            energy = _safe_float(row.get("energy_cost"), column="energy_cost")
            maintenance = _safe_float(row.get("maintenance_cost"), column="maintenance_cost")
            lease = _safe_float(row.get("lease_cost"), column="lease_cost")
            insurance = _safe_float(row.get("insurance_cost"), column="insurance_cost")
            total = _safe_float(row.get("total_cost"), column="total_cost")
            miles = _safe_float(row.get("miles"), column="miles")
        except ValueError as exc:
            log.warning("adp_source: refusing monthly row: %s", type(exc).__name__)
            raise

        output.append({
            "vin": vin,
            "vehicle_id": vid,
            "fleet_id": fid,
            "year_month": row.get("year_month") or "",
            "make": row.get("make") or "Unknown",
            "model": row.get("model") or "Unknown",
            "energy_cost": energy,
            "maintenance_cost": maintenance,
            "lease_cost": lease,
            "insurance_cost": insurance,
            "total_cost": total,
            "cost_per_mile": cost_per_mile,
            "miles": miles,
            "provenance": provenance,  # CMS envelope value always
        })

    return output


# The energy view has the same row set as vehicle_cost_monthly (one row per
# managed vin-month with a cost event), so the same cap applies.
_ENERGY_MONTHLY_MAX_ROWS: int = _COST_MONTHLY_MAX_ROWS

# ADP view columns (ADP spec/fi-energy-view vehicle_energy_monthly.sql final
# SELECT): vin, year_month, fleet_id, kwh, depot_kwh, public_kwh,
# energy_cost, depot_cost, public_cost.  fleet_id is not selected: CMS scopes
# by its own vehicles table, as the monthly read does.
_ENERGY_AMOUNT_COLUMNS: tuple[str, ...] = (
    "kwh", "depot_kwh", "public_kwh", "energy_cost", "depot_cost", "public_cost",
)


def _finite_amount(value: str | None, *, column: str) -> float:
    """``_safe_float`` that also refuses NaN, Infinity and negative values.

    Athena renders a DOUBLE NaN as ``"NaN"``, which ``_safe_float`` would
    accept; a negative kWh or USD amount can't come from the view's sums of
    non-negative event values.  Either is a contract break.
    """
    amount = _safe_float(value, column=column)
    if amount != amount or amount in (float("inf"), float("-inf")) or amount < 0:
        raise ValueError(f"adp_source: out-of-range amount in column {column!r}")
    return amount


def fetch_vehicle_energy_monthly(
    fleet_id: str | None,
    *,
    window_months: int = 12,
    athena_client: Any = None,
    ddb_client: Any = None,
    poll_interval: float = _DEFAULT_POLL_INTERVAL,
    deadline: float | None = None,
    clock: Any = None,
) -> list[dict]:
    """Read ``adp_{stage}_fleet_cost.vehicle_energy_monthly`` for the rolling window.

    Spec 2026-10-27-fi-energy-tab D3.  Same shape of read as
    ``fetch_vehicle_cost_monthly``: one query, no VIN IN-list, rows narrowed in
    Python by the CMS vehicles table, and an unknown ``fleet_id`` returns ``[]``
    without calling Athena.

    Every kWh and USD column is required: the view makes a category's kWh NULL
    when one of its energy events lacks kWh, so a NULL here is a contract break
    and the whole read is refused (raise), never read as 0.

    Returns snake_case rows with keys:
        vin, vehicle_id, fleet_id, year_month,
        kwh, depot_kwh, public_kwh, energy_cost, depot_cost, public_cost,
        provenance
    """
    stage = _require_stage()
    region = os.environ["ADP_REGION"]
    workgroup = os.environ["ATHENA_WORKGROUP"]
    output_loc = os.environ["ATHENA_OUTPUT_LOC"]
    vehicles_table = os.environ["VEHICLES_TABLE_NAME"]
    provenance = _require_provenance_envelope()

    if athena_client is None:
        import boto3
        athena_client = boto3.client("athena", region_name=region)
    if ddb_client is None:
        import boto3
        ddb_client = boto3.client("dynamodb")

    vin_map = _scan_vehicles_table(ddb_client, vehicles_table)

    if fleet_id is not None:
        allowed_vins = {vin for vin, (_vid, fid) in vin_map.items() if fid == fleet_id}
        if not allowed_vins:
            return []

    today = _today()
    start_month = _window_start_date(today, window_months).strftime("%Y-%m")
    _validate_date(start_month + "-01")
    quoted_start_month = _quote_sql_literal(start_month)

    sql = (
        "SELECT e.vin, e.year_month,"
        " e.kwh, e.depot_kwh, e.public_kwh,"
        " e.energy_cost, e.depot_cost, e.public_cost"
        f" FROM adp_{stage}_fleet_cost.vehicle_energy_monthly e"
        f" WHERE e.year_month >= {quoted_start_month}"
    )

    raw_rows = run_query(
        sql,
        athena_client=athena_client,
        workgroup=workgroup,
        results_s3_path=output_loc,
        poll_interval=poll_interval,
        max_rows=_ENERGY_MONTHLY_MAX_ROWS,
        deadline=deadline,
        clock=clock,
    )

    output: list[dict] = []
    for row in raw_rows:
        vin = row.get("vin") or ""
        if not vin:
            continue
        entry = vin_map.get(vin)
        if entry is None:
            continue
        vid, fid = entry
        if fleet_id is not None and fid != fleet_id:
            continue
        try:
            amounts = {
                col: _finite_amount(row.get(col), column=col)
                for col in _ENERGY_AMOUNT_COLUMNS
            }
        except ValueError as exc:
            log.warning("adp_source: refusing energy row: %s", type(exc).__name__)
            raise
        output.append({
            "vin": vin,
            "vehicle_id": vid,
            "fleet_id": fid,
            "year_month": row.get("year_month") or "",
            **amounts,
            "provenance": provenance,
        })

    return output


def fetch_vehicle_cost_outliers(
    fleet_id: str | None,
    *,
    athena_client: Any = None,
    ddb_client: Any = None,
    poll_interval: float = _DEFAULT_POLL_INTERVAL,
    deadline: float | None = None,
    clock: Any = None,
) -> list[dict]:
    """Read ``adp_{stage}_fleet_cost.vehicle_cost_baseline`` for the latest complete month.

    G6-D3: SQL WHERE clause carries both predicates:
        ``(is_outlier = TRUE OR is_energy_outlier = TRUE)``
        ``AND year_month = '<latest complete month>'``

    Output filter (defence in depth): drops any returned row failing either
    predicate, so a test can feed mixed rows and verify only flagged
    latest-month rows come back.

    An unknown ``fleet_id`` returns ``[]`` without calling Athena.

    Each output row has at minimum:
        vin, vehicle_id, fleet_id, year_month,
        cost_per_mile, own_mean, cohort_median,
        ratio_own, ratio_cohort, method, provenance,
        flag ('total' | 'energy' | 'both')
    plus additive fields: severity, cohort_n, energy_excess_usd,
    energy_ratio_cohort, energy_method.
    """
    stage = _require_stage()
    region = os.environ["ADP_REGION"]
    workgroup = os.environ["ATHENA_WORKGROUP"]
    output_loc = os.environ["ATHENA_OUTPUT_LOC"]
    vehicles_table = os.environ["VEHICLES_TABLE_NAME"]
    provenance = _require_provenance_envelope()

    if athena_client is None:
        import boto3
        athena_client = boto3.client("athena", region_name=region)
    if ddb_client is None:
        import boto3
        ddb_client = boto3.client("dynamodb")

    vin_map = _scan_vehicles_table(ddb_client, vehicles_table)

    # fleet_id narrowing — empty result returns [] without Athena call.
    if fleet_id is not None:
        allowed_vins = {vin for vin, (_vid, fid) in vin_map.items() if fid == fleet_id}
        if not allowed_vins:
            return []

    # Latest complete month = last full month before today.
    today = _today()
    first_of_current = today.replace(day=1)
    last_of_prev = first_of_current - datetime.timedelta(days=1)
    latest_month = last_of_prev.strftime("%Y-%m")
    quoted_latest_month = _quote_sql_literal(latest_month)

    sql = (
        f"SELECT vin, year_month, is_outlier, is_energy_outlier,"
        f" cost_per_mile, own_mean, own_months, cohort_median, ratio_own, ratio_cohort,"
        f" method, severity, cohort_n,"
        f" energy_excess_usd, energy_ratio_cohort, energy_method"
        f" FROM adp_{stage}_fleet_cost.vehicle_cost_baseline"
        f" WHERE (is_outlier = TRUE OR is_energy_outlier = TRUE)"
        f" AND year_month = {quoted_latest_month}"
    )
    # ADP columns (ADP main 26a93d69 vehicle_cost_baseline.sql final SELECT):
    # vin, year_month, fleet_id, model, model_year, miles, cost_per_mile,
    # own_mean, own_months, cohort_median, cohort_n, ratio_own, ratio_cohort,
    # is_outlier, severity, method, delta_*_own/cohort,
    # energy_ratio_own, energy_ratio_cohort, energy_excess_usd,
    # is_energy_outlier, energy_method
    # No provenance column — the view carries none (G6-D3).

    raw_rows = run_query(
        sql,
        athena_client=athena_client,
        workgroup=workgroup,
        results_s3_path=output_loc,
        poll_interval=poll_interval,
        max_rows=_COST_OUTLIER_MAX_ROWS,
        deadline=deadline,
        clock=clock,
    )

    output: list[dict] = []
    for row in raw_rows:
        vin = row.get("vin") or ""
        if not vin:
            continue
        entry = vin_map.get(vin)
        if entry is None:
            continue
        vid, fid = entry
        # Output fleet filter (defence in depth).
        if fleet_id is not None and fid != fleet_id:
            continue

        row_year_month = row.get("year_month") or ""
        # Output filter: must be the latest complete month.
        if row_year_month != latest_month:
            continue

        # Output filter: must have at least one outlier flag set.
        is_outlier_val = (row.get("is_outlier") or "").lower() == "true"
        is_energy_outlier_val = (row.get("is_energy_outlier") or "").lower() == "true"
        if not is_outlier_val and not is_energy_outlier_val:
            continue

        # Compute the flag field.
        if is_outlier_val and is_energy_outlier_val:
            flag = "both"
        elif is_outlier_val:
            flag = "total"
        else:
            flag = "energy"

        out_row: dict = {
            "vin": vin,
            "vehicle_id": vid,
            "fleet_id": fid,
            "year_month": row_year_month,
            "cost_per_mile": _nullable_float(row.get("cost_per_mile")),  # NULL stays None
            "own_mean": _nullable_float(row.get("own_mean")),            # NULL stays None
            "cohort_median": _nullable_float(row.get("cohort_median")),  # NULL stays None
            "ratio_own": _nullable_float(row.get("ratio_own")),          # NULL stays None
            "ratio_cohort": _nullable_float(row.get("ratio_cohort")),    # NULL stays None
            "method": row.get("method") or "",
            "provenance": provenance,
            "flag": flag,
        }
        # Additive fields — present when the view returns them.
        # G6-D3: one naming in the snapshot — snake_case throughout.
        # severity: string (attention/soon/routine or NULL)
        # own_months: int (number of months in the own-baseline window)
        # cohort_n: int (Athena returns as string; cast)
        # energy_excess_usd: float (Athena returns as string; cast)
        # energy_ratio_cohort: float (Athena returns as string; cast)
        # energy_method: string
        for src_key, dst_key, cast_fn in [
            ("severity", "severity", str),
            ("own_months", "own_months", _nullable_int),
            ("cohort_n", "cohort_n", _nullable_int),
            ("energy_excess_usd", "energy_excess_usd", _nullable_float),
            ("energy_ratio_cohort", "energy_ratio_cohort", _nullable_float),
            ("energy_method", "energy_method", str),
        ]:
            val = row.get(src_key)
            if val is not None and val != "":
                out_row[dst_key] = cast_fn(val) if cast_fn is not str else val
            else:
                out_row[dst_key] = None

        output.append(out_row)

    return output
