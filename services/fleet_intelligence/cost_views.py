"""Cost-views snapshot — once-a-day S3 snapshot for fleet cost views.

Reads the ADP cost views at most once per day (spec G6-D2) and writes a
compressed JSON snapshot to S3.  Request-path routes read the snapshot;
they never call Athena directly.

The scheduled refresh (``index._rebuild_views``) calls ``refresh_snapshot``
once per hourly Lambda invocation (at :50 since 2026-10-08, issue
2026-10-08-fi-lifecycle-refresh-athena-load); the read rule prevents an Athena
query on every invocation.

Design decisions: G6-D2.
"""
from __future__ import annotations

import datetime
import gzip
import io
import json
import logging
import os
from typing import Any

log = logging.getLogger(__name__)

# Snapshot schema version — bump when the shape changes incompatibly.
SCHEMA_VERSION = 1

# Additive key for the vehicle_energy_monthly rows (spec 2026-10-27-fi-energy-tab
# D3).  A snapshot written before the key existed lacks it and needs one refresh;
# a snapshot whose energy read failed carries it as null and does not.
ENERGY_KEY = "energy"

# Additive field on every monthly row (issues/2026-10-28-cpm-by-oem-shows-one-bar/).
# A snapshot whose rows were read before the field existed needs one refresh.
MODEL_FIELD = "model"


def monthly_rows_carry_model(snapshot: dict) -> bool:
    """True when every monthly row has the ``model`` field (vacuously for none)."""
    return all(
        isinstance(row, dict) and MODEL_FIELD in row
        for row in snapshot.get("monthly") or []
    )

# Read rule thresholds (seconds).
# Refresh Athena when the snapshot is ≥ 24 h old or missing/unreadable, or when it was read
# before the latest daily refresh boundary (below).
_REFRESH_AGE_SECONDS = 86_400          # 24 h
# Daily refresh boundary, UTC (hour, minute). A snapshot read before the most recent boundary
# is due, so the daily read lands on the first hourly run after it (minute 50: 07:50Z).
# Without it the age rule alone drifted an hour later every day: readAt is written a minute or
# two after the run starts, so the same run the next day sees 23 h 58 min (< 24 h) and the read
# moves to the next run (08:52Z on 2026-12-07 → 12:52Z on 2026-12-11; issue
# 2026-12-11-fi-cost-snapshot-refresh-drifts). 07:30Z follows ADP's energy_daily job
# (`energy_daily_stack.py` SCHEDULE cron(55 6 * * ? *), 900 s timeout: done by 07:10Z), so the
# day's new energy rows reach the views the same morning. Move them together.
_DAILY_REFRESH_BOUNDARY_UTC = (7, 30)
# Treat a snapshot with readAt > 5 min in the future as clock-skew invalid.
_MAX_FUTURE_SECONDS = 300              # 5 min
# Retry after a failed read once the attempt marker is old enough (interval − timeout).
# 2,700 s = 3,600 s (hourly interval) − 900 s (FI Lambda timeout): the marker is written
# after the run's Athena reads, so the minimum age seen by the next hourly run is
# interval − timeout.  3,000 s was too large: a run finishing at :59 writes the marker
# at :59 + reads_time; the next run checks at :59 + 3600 − reads_time, giving an age of
# ~3600 − 2*reads_time, which can be below 3000 s and miss the retry guarantee.
# (See decisions.md 2026-10-27 ~17:55Z; issue 2026-10-08-fi-lifecycle-refresh-athena-load.)
_ATTEMPT_COOL_DOWN_SECONDS = 2_700    # interval − timeout
# Use rule: answers from a snapshot younger than 30 h; otherwise stale.
_USE_AGE_LIMIT_SECONDS = 108_000      # 30 h

# call 28: gzip-bomb guard on read_snapshot.
# If the compressed body reaches this size the snapshot is treated as unusable
# (the FI role writes the snapshot, so this is defence-in-depth).
_MAX_COMPRESSED_BYTES = 10 * 1024 * 1024   # 10 MiB compressed
_MAX_DECOMPRESSED_BYTES = 128 * 1024 * 1024  # 128 MiB decompressed


def attempt_cool_down_expired(marker_age_seconds: float) -> bool:
    """Return True if the marker is old enough that a new attempt is allowed.

    The comparison is ``>=`` (inclusive at the threshold).  The caller in index.py
    uses this predicate so the retry decision is tested directly in test_cost_source.py
    rather than only through a constant pin.
    """
    return marker_age_seconds >= _ATTEMPT_COOL_DOWN_SECONDS


def _snapshot_key(output_prefix: str, window_months: int) -> str:
    """S3 key for the snapshot object."""
    return f"{output_prefix}_cache/fi-cost-snapshot-v1/w{window_months}/snapshot.json.gz"


def _attempt_key(output_prefix: str, window_months: int) -> str:
    """S3 key for the attempt marker object."""
    return f"{output_prefix}_cache/fi-cost-snapshot-v1/w{window_months}/attempt.json"


def _snapshot_bucket() -> str:
    """The results S3 bucket (prefix of ATHENA_OUTPUT_LOC)."""
    loc = os.environ.get("ATHENA_OUTPUT_LOC", "")
    if loc.startswith("s3://"):
        return loc[5:].split("/", 1)[0]
    raise ValueError(f"Cannot derive snapshot bucket from ATHENA_OUTPUT_LOC={loc!r}")


def _snapshot_prefix() -> str:
    """The key prefix within the bucket (ATHENA_OUTPUT_LOC path portion)."""
    loc = os.environ.get("ATHENA_OUTPUT_LOC", "")
    if loc.startswith("s3://"):
        parts = loc[5:].split("/", 1)
        return parts[1] if len(parts) > 1 else ""
    return ""


def _utcnow() -> datetime.datetime:
    """Return UTC now. Tests patch this."""
    return datetime.datetime.now(datetime.timezone.utc)


def read_snapshot(
    s3_client: Any,
    window_months: int,
) -> dict | None:
    """Load the snapshot from S3.

    Returns the parsed dict, or None when the snapshot is absent, unreadable,
    of a different schema or window, has a ``readAt`` too far in the future,
    or exceeds the compressed/decompressed size caps (call 28 gzip-bomb guard).
    Does NOT apply the 24 h staleness or 30 h use-limit checks; callers decide.
    """
    bucket = _snapshot_bucket()
    prefix = _snapshot_prefix()
    key = _snapshot_key(prefix, window_months)
    try:
        body = s3_client.get_object(Bucket=bucket, Key=key)["Body"].read()
        # call 28: cap compressed body before decompression.  A body at or above
        # _MAX_COMPRESSED_BYTES is either a bomb or an unrecognisably large
        # snapshot — either way treat it as unusable.
        if len(body) >= _MAX_COMPRESSED_BYTES:
            return None
        # call 28: cap decompressed size.  Read _MAX_DECOMPRESSED_BYTES + 1 bytes
        # so that a body exactly at the limit is detected (not silently accepted).
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz:
            data_bytes = gz.read(_MAX_DECOMPRESSED_BYTES + 1)
        if len(data_bytes) > _MAX_DECOMPRESSED_BYTES:
            return None
        data = json.loads(data_bytes)
    except Exception:  # noqa: BLE001
        return None
    if data.get("schemaVersion") != SCHEMA_VERSION:
        return None
    if data.get("windowMonths") != window_months:
        return None
    read_at_str = data.get("readAt", "")
    try:
        read_at = datetime.datetime.fromisoformat(read_at_str)
    except (ValueError, TypeError):
        return None
    now = _utcnow()
    if read_at.tzinfo is None:
        read_at = read_at.replace(tzinfo=datetime.timezone.utc)
    if (read_at - now).total_seconds() > _MAX_FUTURE_SECONDS:
        return None
    return data


def write_snapshot(
    s3_client: Any,
    window_months: int,
    read_at: datetime.datetime,
    data_month: str,
    monthly_rows: list[dict],
    outlier_rows: list[dict],
    energy_rows: list[dict] | None = None,
    energy_error: str | None = None,
) -> None:
    """Compress and write the snapshot to S3.

    ``energy_rows`` are the ``vehicle_energy_monthly`` rows (spec
    2026-10-27-fi-energy-tab D3).  ``None`` means the energy read failed:
    the snapshot is still written, with ``energy: null`` and the exception
    type in ``energyError``, so the cost views keep refreshing.
    """
    bucket = _snapshot_bucket()
    prefix = _snapshot_prefix()
    key = _snapshot_key(prefix, window_months)
    payload = {
        "schemaVersion": SCHEMA_VERSION,
        "readAt": read_at.isoformat(),
        "windowMonths": window_months,
        "dataMonth": data_month,
        "monthly": monthly_rows,
        "outliers": outlier_rows,
        ENERGY_KEY: energy_rows,
    }
    if energy_rows is None:
        payload["energyError"] = energy_error or "unknown"
    body = gzip.compress(json.dumps(payload).encode())
    # read_snapshot refuses a body at _MAX_COMPRESSED_BYTES, which would stop every
    # cost route; the energy rows roughly double the body (review cycle 1 S1).
    if len(body) >= _MAX_COMPRESSED_BYTES // 2:
        log.warning("cost_views: snapshot is %d bytes compressed, over half the %d-byte read cap",
                    len(body), _MAX_COMPRESSED_BYTES)
    else:
        log.info("cost_views: snapshot is %d bytes compressed", len(body))
    s3_client.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json")


def write_attempt_marker(s3_client: Any, window_months: int) -> None:
    """Write the attempt marker before starting the Athena reads."""
    bucket = _snapshot_bucket()
    prefix = _snapshot_prefix()
    key = _attempt_key(prefix, window_months)
    now = _utcnow()
    body = json.dumps({"attemptAt": now.isoformat()}).encode()
    try:
        s3_client.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json")
    except Exception:  # noqa: BLE001
        log.warning("cost_views: failed to write attempt marker")


def attempt_marker_age_seconds(s3_client: Any, window_months: int) -> float:
    """Return age of the attempt marker in seconds, or +inf if absent."""
    bucket = _snapshot_bucket()
    prefix = _snapshot_prefix()
    key = _attempt_key(prefix, window_months)
    try:
        body = s3_client.get_object(Bucket=bucket, Key=key)["Body"].read()
        data = json.loads(body)
        attempt_at = datetime.datetime.fromisoformat(data["attemptAt"])
    except Exception:  # noqa: BLE001
        return float("inf")
    now = _utcnow()
    if attempt_at.tzinfo is None:
        attempt_at = attempt_at.replace(tzinfo=datetime.timezone.utc)
    return (now - attempt_at).total_seconds()


def snapshot_needs_refresh(snapshot: dict | None) -> bool:
    """True when the snapshot is absent, its readAt is ≥ 24 h old, it predates
    the energy rows (no ``energy`` key at all; a null value doesn't count), or
    any monthly row predates the ``model`` field (the CPM-by-model grouping,
    issues/2026-10-28-cpm-by-oem-shows-one-bar/)."""
    if snapshot is None:
        return True
    if ENERGY_KEY not in snapshot:
        return True
    if not monthly_rows_carry_model(snapshot):
        return True
    return snapshot_is_due_by_age(snapshot)


def latest_daily_boundary(now: datetime.datetime) -> datetime.datetime:
    """The most recent daily refresh boundary at or before ``now`` (UTC)."""
    hour, minute = _DAILY_REFRESH_BOUNDARY_UTC
    now_utc = now.astimezone(datetime.timezone.utc)
    boundary = now_utc.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if boundary > now_utc:
        boundary -= datetime.timedelta(days=1)
    return boundary


def snapshot_is_due_by_age(snapshot: dict) -> bool:
    """True when the snapshot's readAt is ≥ 24 h old, predates the latest daily refresh
    boundary (``_DAILY_REFRESH_BOUNDARY_UTC``), or is unreadable (the age rule alone).

    False means a refresh was asked for only because the snapshot predates a newer
    format (energy rows, model field). If that refresh fails, the caller keeps
    serving the snapshot it read rather than publishing nothing.
    """
    read_at_str = snapshot.get("readAt", "")
    try:
        read_at = datetime.datetime.fromisoformat(read_at_str)
    except (ValueError, TypeError):
        return True
    if read_at.tzinfo is None:
        read_at = read_at.replace(tzinfo=datetime.timezone.utc)
    now = _utcnow()
    if read_at < latest_daily_boundary(now):
        return True
    return (now - read_at).total_seconds() >= _REFRESH_AGE_SECONDS


def snapshot_is_usable(snapshot: dict | None) -> bool:
    """True when the snapshot's readAt is < 30 h old."""
    if snapshot is None:
        return False
    read_at_str = snapshot.get("readAt", "")
    try:
        read_at = datetime.datetime.fromisoformat(read_at_str)
    except (ValueError, TypeError):
        return False
    if read_at.tzinfo is None:
        read_at = read_at.replace(tzinfo=datetime.timezone.utc)
    now = _utcnow()
    return (now - read_at).total_seconds() < _USE_AGE_LIMIT_SECONDS
