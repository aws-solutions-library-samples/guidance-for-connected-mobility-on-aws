"""Precomputed Fleet Intelligence views for the Lifecycle and cost-per-mile routes.

Issues: issues/2026-09-25-fleet-lifecycle-athena-queue-delay-504/ (why Athena is
kept out of the request path) and issues/2026-10-06-fi-lifecycle-cache-fleet-scale/
(why the request reads a precomputed view rather than the rows behind it).

Why this exists
---------------
``GET /api/v1/fleet-intelligence/lifecycle`` is the CMS landing page. Its inputs
come from Athena, whose on-demand queue time in us-east-1 has no upper bound
(79s, 197s and 354s observed against a warm workgroup), while API Gateway gives up
at 29s. So Athena runs only in a scheduled invocation of the same Lambda
(EventBridge, hourly at :50), which reads every cost and tire-health row with a
long poll budget.

Until 2026-10-06 that refresh stored the raw portal-wide rows in one object, and
every request downloaded and parsed all of them: 33.6 MB and 7 s at 4,250
vehicles, whatever fleet was asked for. Now the refresh also does the work that
was per request (vehicle metadata, per-vehicle analysis, grouping) and stores one
small view per scope. A request reads one view and answers in about a second.

Layout (under ``ATHENA_OUTPUT_LOC``, so the role's existing grant and the
prefix's 7-day expiry apply)::

    _cache/fi-views-v2/w{window}/manifest.json
    _cache/fi-views-v2/w{window}/{generation}/{kind}/{name}.json.gz

* ``kind`` is ``lifecycle`` (per-vehicle lifecycle facts and the monthly trend),
  ``series`` (per-vehicle cost series, sharded by vehicleId) or ``cpm`` (the four
  cost-per-mile results).
* ``name`` is ``all`` for the portal-wide scope, ``fleet-<sha256(fleetId)>`` for
  one fleet, or ``shard-NN`` for series. Hashing keeps a caller-supplied fleetId
  out of the key's structure.
* Each refresh writes every view under a new ``generation``, then the manifest
  last. The manifest names the generation, when it was computed, and which fleets
  have views. A reader takes the generation from the manifest, so it never mixes
  two refreshes and never serves a fleet's view from before a vehicle moved fleets.
  Old generations are never overwritten. After a successful refresh,
  ``prune`` deletes superseded ones, keeping the manifest's generation, any
  newer one and the two before it; the 7-day expiry is the backstop.

What is safe to share across fleets
-----------------------------------
Each fleet's view is built from the rows whose stamped ``fleetId`` equals that
fleet exactly (``index._rows_by_fleet``); a row without one belongs to no fleet.
Every view records its scope, and the reader refuses a view whose scope,
generation, kind or window differs from what it asked for.

Staleness is surfaced, not hidden: responses carry the manifest's ``computedAt``.
A manifest older than ``MAX_AGE_SECONDS``, or dated in the future beyond a small
clock-skew allowance, is unavailable, and so is any malformed object. Unavailable
means ``ViewUnavailable``; the route answers 503 at once and never falls back to
Athena.
"""
from __future__ import annotations

import datetime
import gzip
import hashlib
import json
import logging
import os
import re
import secrets
import threading
from typing import Any

_LOG = logging.getLogger(__name__)

VIEWS_SCHEMA_VERSION = 2

# ADP cost and tire data change at most daily. Six hours tolerates five failed
# refreshes in a row (the schedule runs hourly, at :50) before the routes stop
# trusting the views; the stale alarm fires first (ui_stack.py).
MAX_AGE_SECONDS = 6 * 60 * 60

# A computed_at slightly in the future is clock skew between Lambda hosts; one far
# in the future is corruption and must not be treated as fresh forever.
_MAX_FUTURE_SKEW_SECONDS = 5 * 60

KIND_LIFECYCLE = "lifecycle"
KIND_SERIES = "series"
KIND_CPM = "cpm"
KIND_RECALL = "recall"
KIND_WARRANTY = "warranty"
KIND_HEALTH = "health"
KIND_REBALANCE = "rebalance"
_KINDS = frozenset({KIND_LIFECYCLE, KIND_SERIES, KIND_CPM, KIND_RECALL, KIND_WARRANTY, KIND_HEALTH, KIND_REBALANCE})

# Fleet-health view groups (spec 2026-10-05-fi-fleet-health-stage-d D4/D6/D7). Each group
# has its own root and manifest, so one group's failed refresh never hides another's views.
HEALTH_GROUPS = ("faults", "pm", "findings")

# Per-vehicle cost series are split into this many objects by a hash of the
# vehicleId, so the per-vehicle route reads ~1/16 of the series.
SERIES_SHARDS = 16

_GENERATION_RE = re.compile(r"\d{8}T\d{12}Z-[0-9a-f]{8}")

# Reasons a view is unavailable. Fixed tokens: they reach the response and logs.
REASON_NOT_COMPUTED = "not_computed"
REASON_STALE = "stale"
REASON_UNEXPECTED_SHAPE = "unexpected_shape"
REASON_READ_FAILED = "read_failed"


class ViewUnavailable(Exception):
    """No usable view: the route answers 503 with ``reason``.

    ``last_computed_at`` is set only from a parsed, tz-aware manifest timestamp,
    never from raw object content.
    """

    def __init__(self, reason: str, last_computed_at: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.last_computed_at = last_computed_at


def utcnow() -> datetime.datetime:
    """Return the current UTC time. Tests patch this symbol."""
    return datetime.datetime.now(datetime.timezone.utc)


_CLIENT_LOCK = threading.Lock()
_DEFAULT_CLIENT: Any = None


def _client(s3_client: Any) -> Any:
    """The S3 client: ``s3_client`` if given, else one shared client per process.

    Building a client costs ~100 ms on a 512 MB Lambda, and a Lifecycle request
    makes three S3 reads, so the default client is built once and reused across
    warm invocations (boto3 clients are thread-safe; building one is not, hence
    the lock).
    """
    global _DEFAULT_CLIENT
    if s3_client is not None:
        return s3_client
    with _CLIENT_LOCK:
        if _DEFAULT_CLIENT is None:
            import boto3  # lazy — module import needs no AWS creds

            # The results bucket lives in the ADP region; pin it rather than rely
            # on S3's cross-region redirect from the Lambda's own region.
            _DEFAULT_CLIENT = boto3.client(
                "s3", region_name=os.environ.get("ADP_REGION") or None
            )
        return _DEFAULT_CLIENT


def _parse_computed_at(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def views_root(window_months: int) -> tuple[str, str] | None:
    """``(bucket, prefix)`` for one window's lifecycle/series views, or None if unconfigured.

    Derived from ``ATHENA_OUTPUT_LOC`` (``s3://bucket/prefix/``) so the views sit
    under the results prefix the role can already write.
    """
    loc = os.environ.get("ATHENA_OUTPUT_LOC", "")
    if not loc.startswith("s3://"):
        return None
    bucket, _, prefix = loc[len("s3://"):].partition("/")
    if not bucket:
        return None
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return bucket, f"{prefix}_cache/fi-views-v2/w{int(window_months)}/"


def cost_views_root(window_months: int) -> tuple[str, str] | None:
    """``(bucket, prefix)`` for one window's CPM views, or None if unconfigured.

    CPM views always live under a separate root from lifecycle/series so that a
    lifecycle failure never blocks CPM and vice versa — even when
    ``FI_WINDOW_MONTHS == FI_LIFECYCLE_WINDOW_MONTHS`` (G6-D2).
    """
    loc = os.environ.get("ATHENA_OUTPUT_LOC", "")
    if not loc.startswith("s3://"):
        return None
    bucket, _, prefix = loc[len("s3://"):].partition("/")
    if not bucket:
        return None
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return bucket, f"{prefix}_cache/fi-cost-views-v1/w{int(window_months)}/"


def recall_views_root() -> tuple[str, str] | None:
    """``(bucket, prefix)`` for the recall views, or None if unconfigured."""
    loc = os.environ.get("ATHENA_OUTPUT_LOC", "")
    if not loc.startswith("s3://"):
        return None
    bucket, _, prefix = loc[len("s3://"):].partition("/")
    if not bucket:
        return None
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return bucket, f"{prefix}_cache/fi-recall-views-v1/"


RECALL_CAMPAIGN_INDEX_SCHEMA_VERSION = 1


def recall_campaign_index_location() -> tuple[str, str] | None:
    """``(bucket, key)`` of the recall campaign index the OTA API reads (SDV OTA D-223a), or None if unconfigured.

    One object, ``<results prefix>_cache/fi-recall-campaign-index-v1/index.json``, beside the recall views.
    ``deployment/stacks/_fleet_intelligence_naming.RECALL_CAMPAIGN_INDEX_KEY`` is the same key for the OTA
    API role's grant; a stack test keeps the two equal.
    """
    loc = os.environ.get("ATHENA_OUTPUT_LOC", "")
    if not loc.startswith("s3://"):
        return None
    bucket, _, prefix = loc[len("s3://"):].partition("/")
    if not bucket:
        return None
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return bucket, f"{prefix}_cache/fi-recall-campaign-index-v1/index.json"


def publish_recall_campaign_index(index: dict[str, Any], *, s3_client: Any = None) -> bool:
    """Write the recall campaign index. Returns False (nothing written) when the stored index is newer.

    Same overlap rule as ``publish``: a slower refresh never replaces an index computed later, unless the
    stored one is dated in the future (readers refuse it, so it must not block later refreshes). Raises on
    any write failure and when the location is not configured.
    """
    loc = recall_campaign_index_location()
    if loc is None:
        raise RuntimeError("recall campaign index location is not configured")
    computed_at = _parse_computed_at(index.get("computed_at"))
    if computed_at is None:
        raise ValueError("recall campaign index has no timezone-aware computed_at")
    bucket, key = loc
    client = _client(s3_client)
    current: datetime.datetime | None = None
    try:
        current = _parse_computed_at(json.loads(client.get_object(Bucket=bucket, Key=key)["Body"].read())
                                     .get("computed_at"))
    except Exception:  # noqa: BLE001 - missing or unreadable: nothing newer to protect
        current = None
    future_limit = utcnow() + datetime.timedelta(seconds=_MAX_FUTURE_SKEW_SECONDS)
    if current is not None and computed_at < current <= future_limit:
        _LOG.warning("recall campaign index not written: a newer index is already stored")
        return False
    client.put_object(
        Bucket=bucket, Key=key,
        Body=json.dumps(index, separators=(",", ":")).encode("utf-8"),
        ContentType="application/json",
    )
    return True


def warranty_views_root() -> tuple[str, str] | None:
    """``(bucket, prefix)`` for the warranty views, or None if unconfigured."""
    loc = os.environ.get("ATHENA_OUTPUT_LOC", "")
    if not loc.startswith("s3://"):
        return None
    bucket, _, prefix = loc[len("s3://"):].partition("/")
    if not bucket:
        return None
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return bucket, f"{prefix}_cache/fi-warranty-views-v1/"


def rebalance_views_root() -> tuple[str, str] | None:
    """``(bucket, prefix)`` for the fleet-rebalancing views, or None if unconfigured."""
    loc = os.environ.get("ATHENA_OUTPUT_LOC", "")
    if not loc.startswith("s3://"):
        return None
    bucket, _, prefix = loc[len("s3://"):].partition("/")
    if not bucket:
        return None
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return bucket, f"{prefix}_cache/fi-rebalance-v1/"


def health_views_root(group: str) -> tuple[str, str] | None:
    """``(bucket, prefix)`` for one fleet-health view group, or None if unconfigured."""
    if group not in HEALTH_GROUPS:
        raise ValueError("unknown health view group")
    loc = os.environ.get("ATHENA_OUTPUT_LOC", "")
    if not loc.startswith("s3://"):
        return None
    bucket, _, prefix = loc[len("s3://"):].partition("/")
    if not bucket:
        return None
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return bucket, f"{prefix}_cache/fi-health-{group}-v1/"


def scope_name(fleet_id: str | None) -> str:
    """Object name for a scope: ``all`` or ``fleet-<sha256 of the fleetId>``."""
    if fleet_id is None:
        return "all"
    return "fleet-" + hashlib.sha256(fleet_id.encode("utf-8")).hexdigest()


def series_shard(vehicle_id: str) -> int:
    """Which series shard holds ``vehicle_id``."""
    digest = hashlib.sha256(vehicle_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % SERIES_SHARDS


def series_shard_name(shard: int) -> str:
    return f"shard-{shard:02d}"


def _view_key(prefix: str, generation: str, kind: str, name: str) -> str:
    return f"{prefix}{generation}/{kind}/{name}.json.gz"


def _manifest_key(prefix: str) -> str:
    return f"{prefix}manifest.json"


def publish(
    window_months: int,
    views: list[tuple[str, str, dict[str, Any], dict[str, Any]]],
    *,
    computed_at: datetime.datetime,
    kinds: list[str],
    fleets: list[str],
    s3_client: Any = None,
    root: tuple[str, str] | None = None,
    extra: dict[str, Any] | None = None,
) -> str:
    """Write ``views`` under a new generation, then the manifest. Returns the generation.

    ``views`` is a list of ``(kind, name, scope, body)``; each object carries the
    envelope (schema, kind, generation, window, scope) plus ``body``'s keys.
    Raises on any failure, before the manifest is written, so a failed refresh
    leaves the previous generation in place.

    ``root`` overrides ``views_root(window_months)``; pass ``cost_views_root(window)``
    for CPM views so lifecycle and CPM always have separate manifests (G6-D2).

    Two refreshes can overlap (a hand-invoked refresh beside the hourly one,
    either of which can run up to 14 minutes). The manifest is not written when
    the current one was computed later than this refresh, so a slow run never puts
    older views back. The check is a read before the write, not an atomic
    compare: two refreshes finishing within the same moment could still race,
    which is no worse than the overlap itself.
    """
    root = root if root is not None else views_root(window_months)
    if root is None:
        raise RuntimeError("view location is not configured")
    if any(k not in _KINDS for k in kinds) or any(v[0] not in kinds for v in views):
        raise ValueError("unknown view kind")
    bucket, prefix = root
    generation = computed_at.astimezone(datetime.timezone.utc).strftime(
        "%Y%m%dT%H%M%S%fZ"
    ) + "-" + secrets.token_hex(4)
    client = _client(s3_client)
    for kind, name, scope, body in views:
        payload = {
            "schemaVersion": VIEWS_SCHEMA_VERSION,
            "kind": kind,
            "generation": generation,
            "windowMonths": window_months,
            "scope": scope,
            **body,
        }
        data = gzip.compress(
            json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"),
            compresslevel=6,
        )
        client.put_object(
            Bucket=bucket, Key=_view_key(prefix, generation, kind, name), Body=data,
            ContentType="application/gzip",
        )
    current, current_generation = _current_manifest(client, bucket, _manifest_key(prefix))
    # A current manifest dated in the future (corruption, a manual write, a bad
    # clock) is one readers refuse; it must not block every later refresh too.
    future_limit = utcnow() + datetime.timedelta(seconds=_MAX_FUTURE_SKEW_SECONDS)
    if current is not None and computed_at < current <= future_limit:
        _LOG.warning("views not published: a newer generation is already published")
        return generation
    manifest = {
        "schemaVersion": VIEWS_SCHEMA_VERSION,
        "generation": generation,
        "computedAt": computed_at.isoformat(),
        "windowMonths": window_months,
        "kinds": sorted(kinds),
        "fleets": sorted(fleets),
        "seriesShards": SERIES_SHARDS,
    }
    if extra:
        manifest.update(extra)
    # The generation this manifest replaces: a request that read the old manifest
    # a moment ago is still reading it, so `prune` never deletes it.
    if current_generation is not None:
        manifest["previousGeneration"] = current_generation
    client.put_object(
        Bucket=bucket, Key=_manifest_key(prefix),
        Body=json.dumps(manifest, separators=(",", ":")).encode("utf-8"),
        ContentType="application/json",
    )
    return generation


def _current_manifest(client: Any, bucket: str, key: str) -> tuple[datetime.datetime | None, str | None]:
    """``(computedAt, generation)`` of the published manifest; each None when missing or unreadable."""
    try:
        m = json.loads(client.get_object(Bucket=bucket, Key=key)["Body"].read())
    except Exception:  # noqa: BLE001 — missing or unreadable: publish over it
        return None, None
    if not isinstance(m, dict):
        return None, None
    generation = m.get("generation")
    if not isinstance(generation, str) or not _GENERATION_RE.fullmatch(generation):
        generation = None
    return _parse_computed_at(m.get("computedAt")), generation


# Generations older than the manifest's that a prune keeps, besides the one the
# manifest replaced (recorded as `previousGeneration`, always kept). Two, as a
# margin for overlapping refreshes (issue 2026-10-06-fi-cache-generations-
# accumulate).
PRUNE_KEEP_OLDER = 2

# Most generations one prune removes, so a large backlog (the first prune after
# a deploy finds up to 7 days of them) drains over several runs instead of
# lengthening one refresh. Steady state removes one per run.
PRUNE_MAX_GENERATIONS = 50

_S3_ERROR_CODE_RE = re.compile(r"[A-Za-z]{1,64}")


class PruneDeleteError(RuntimeError):
    """S3 reported per-key delete errors. ``codes`` holds only S3 error codes
    (e.g. ``AccessDenied``), never keys or messages."""

    def __init__(self, codes: list[str]):
        super().__init__("some view objects were not deleted")
        self.codes = codes


def _published_generation(client: Any, bucket: str, key: str) -> tuple[str, str | None] | None:
    """``(generation, previousGeneration)`` the published manifest names, or None
    if it is missing or malformed. A malformed previousGeneration is None."""
    try:
        m = json.loads(client.get_object(Bucket=bucket, Key=key)["Body"].read())
    except Exception:  # noqa: BLE001 — missing or unreadable: prune nothing
        return None
    if not isinstance(m, dict) or m.get("schemaVersion") != VIEWS_SCHEMA_VERSION:
        return None
    generation = m.get("generation")
    if not isinstance(generation, str) or not _GENERATION_RE.fullmatch(generation):
        return None
    previous = m.get("previousGeneration")
    if not isinstance(previous, str) or not _GENERATION_RE.fullmatch(previous):
        previous = None
    return generation, previous


def _list_generations(client: Any, bucket: str, prefix: str) -> list[str]:
    """Every generation name directly under ``prefix``, sorted (oldest first).

    Only prefixes whose name is a well-formed generation count; anything else
    under the window (the manifest, an unexpected folder) is never a candidate.
    """
    names: list[str] = []
    kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix, "Delimiter": "/"}
    while True:
        page = client.list_objects_v2(**kwargs)
        for entry in page.get("CommonPrefixes") or []:
            p = entry.get("Prefix", "")
            if p.startswith(prefix) and p.endswith("/"):
                name = p[len(prefix):-1]
                if _GENERATION_RE.fullmatch(name):
                    names.append(name)
        token = page.get("NextContinuationToken")
        if not page.get("IsTruncated") or not token:
            break
        kwargs["ContinuationToken"] = token
    return sorted(names)


def _prunable(generations: list[str], published: str, previous: str | None = None) -> list[str]:
    """The generations a prune may delete, oldest first.

    Never ``published`` and never one newer than it (a refresh still writing
    its views has no manifest yet); never ``previous`` (the generation the
    manifest replaced: a request may still be reading it); never the
    ``PRUNE_KEEP_OLDER`` newest older ones, which keep a margin when failed
    publishes left folders between the two.
    """
    older = [g for g in generations if g < published]
    keep = PRUNE_KEEP_OLDER
    return [g for g in older[: max(len(older) - keep, 0)] if g != previous]


def _delete_generation(client: Any, bucket: str, gen_prefix: str) -> None:
    """Delete every object under one generation's prefix."""
    kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": gen_prefix}
    while True:
        page = client.list_objects_v2(**kwargs)
        keys = [
            o["Key"] for o in page.get("Contents") or []
            if isinstance(o.get("Key"), str) and o["Key"].startswith(gen_prefix)
        ]
        for i in range(0, len(keys), 1000):
            response = client.delete_objects(
                Bucket=bucket,
                Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]], "Quiet": True},
            )
            errors = response.get("Errors")
            if errors:
                codes = sorted({
                    e["Code"] for e in errors
                    if isinstance(e, dict) and isinstance(e.get("Code"), str)
                    and _S3_ERROR_CODE_RE.fullmatch(e["Code"])
                })
                raise PruneDeleteError(codes)
        token = page.get("NextContinuationToken")
        if not page.get("IsTruncated") or not token:
            break
        kwargs["ContinuationToken"] = token


def prune(
    window_months: int, *, s3_client: Any = None,
    deadline: float | None = None, clock: Any = None,
    root: tuple[str, str] | None = None,
) -> int:
    """Delete superseded generations of one window's views. Returns how many were removed.

    Reads the CURRENT manifest (another refresh may have published since this
    one did) and deletes only generations older than the one it names, keeping
    the one it replaced (``previousGeneration``) and the ``PRUNE_KEEP_OLDER``
    newest older ones, at most ``PRUNE_MAX_GENERATIONS`` per call, oldest first.
    A missing or malformed manifest deletes nothing. With ``deadline`` and
    ``clock`` (the refresh's), it stops before a generation once the deadline
    has passed, so pruning cannot push a published refresh past the Lambda
    timeout.

    ``root`` overrides ``views_root(window_months)``; pass ``cost_views_root(window)``
    for CPM views.

    Never raises: the views are already published, and the results prefix's
    7-day expiry removes whatever a failed prune leaves. Failures are logged by
    exception type, plus S3 error codes for per-key delete errors (never bucket
    or key names, which messages can carry).
    """
    effective_root = root if root is not None else views_root(window_months)
    if effective_root is None:
        return 0
    bucket, prefix = effective_root
    removed = 0
    try:
        client = _client(s3_client)
        names = _published_generation(client, bucket, _manifest_key(prefix))
        if names is None:
            _LOG.warning("views not pruned: no usable manifest for w%d", window_months)
            return 0
        published, previous = names
        for generation in _prunable(_list_generations(client, bucket, prefix), published, previous)[
            :PRUNE_MAX_GENERATIONS
        ]:
            if deadline is not None and clock is not None and clock() >= deadline:
                _LOG.warning("views prune stopped at the refresh deadline: w%d", window_months)
                break
            _delete_generation(client, bucket, f"{prefix}{generation}/")
            removed += 1
    except PruneDeleteError as exc:
        _LOG.error("views prune failed: w%d %s codes=%s",
                   window_months, type(exc).__name__, ",".join(exc.codes) or "-")
    except Exception as exc:  # noqa: BLE001 — see docstring
        _LOG.error("views prune failed: w%d %s", window_months, type(exc).__name__)
    return removed


def _read(client: Any, bucket: str, key: str, last_at: str | None) -> bytes:
    try:
        return client.get_object(Bucket=bucket, Key=key)["Body"].read()
    except Exception as exc:  # noqa: BLE001 — NoSuchKey before the first refresh is normal
        code = ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code")
        if code in ("NoSuchKey", "404", "NotFound") or type(exc).__name__ == "NoSuchKey":
            raise ViewUnavailable(REASON_NOT_COMPUTED, last_at) from None
        # Only the exception TYPE: messages may carry bucket and key names.
        _LOG.warning("fleet-intelligence view read failed: %s", type(exc).__name__)
        raise ViewUnavailable(REASON_READ_FAILED, last_at) from None


def load_manifest(window_months: int, *, kind: str, s3_client: Any = None, root: tuple[str, str] | None = None, max_age_seconds: int = MAX_AGE_SECONDS) -> dict[str, Any]:
    """The current manifest for ``window_months``, if fresh and well formed.

    Raises ``ViewUnavailable`` otherwise, or when it lists no ``kind`` views.
    Returns ``{generation, computedAt, windowMonths, fleets (frozenset), bucket,
    prefix}``.

    ``root`` overrides ``views_root(window_months)``; pass ``cost_views_root(window)``
    for CPM views.
    """
    effective_root = root if root is not None else views_root(window_months)
    if effective_root is None:
        raise ViewUnavailable(REASON_NOT_COMPUTED)
    bucket, prefix = effective_root
    raw = _read(_client(s3_client), bucket, _manifest_key(prefix), None)
    try:
        m = json.loads(raw)
    except (ValueError, RecursionError):
        raise ViewUnavailable(REASON_UNEXPECTED_SHAPE) from None
    if not isinstance(m, dict) or m.get("schemaVersion") != VIEWS_SCHEMA_VERSION:
        raise ViewUnavailable(REASON_UNEXPECTED_SHAPE)
    computed_at = _parse_computed_at(m.get("computedAt"))
    if computed_at is None:
        raise ViewUnavailable(REASON_UNEXPECTED_SHAPE)
    last_at = computed_at.isoformat()
    age = (utcnow() - computed_at).total_seconds()
    if age < -_MAX_FUTURE_SKEW_SECONDS:
        raise ViewUnavailable(REASON_UNEXPECTED_SHAPE)
    if age > max_age_seconds:
        raise ViewUnavailable(REASON_STALE, last_at)
    generation = m.get("generation")
    kinds = m.get("kinds")
    fleets = m.get("fleets")
    if (
        not isinstance(generation, str) or not _GENERATION_RE.fullmatch(generation)
        or not _is_int(m.get("windowMonths")) or m["windowMonths"] != window_months
        or m.get("seriesShards") != SERIES_SHARDS
        or not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds)
        or not isinstance(fleets, list) or not all(isinstance(f, str) for f in fleets)
    ):
        raise ViewUnavailable(REASON_UNEXPECTED_SHAPE, last_at)
    if kind not in kinds:
        # This window's refresh does not build that view (e.g. the configured
        # windows changed): nothing to serve yet.
        raise ViewUnavailable(REASON_NOT_COMPUTED, last_at)
    result: dict[str, Any] = {
        "generation": generation,
        "computedAt": m["computedAt"],
        "windowMonths": window_months,
        "fleets": frozenset(fleets),
        "bucket": bucket,
        "prefix": prefix,
    }
    # Pass through extra fields written by the publisher (e.g. snapshotReadAt
    # for CPM manifests, call 19 / G6-D2).
    for extra_key in ("snapshotReadAt",):
        if extra_key in m:
            result[extra_key] = m[extra_key]
    return result


def load_view(
    manifest: dict[str, Any],
    kind: str,
    name: str,
    *,
    scope: dict[str, Any],
    s3_client: Any = None,
) -> dict[str, Any]:
    """One view of the manifest's generation, checked against what was asked for.

    The view's kind, generation, window and ``scope`` must all equal the request's,
    so a view written for another fleet, refresh or window is never served.
    Raises ``ViewUnavailable`` otherwise.
    """
    last_at = manifest["computedAt"]
    raw = _read(
        _client(s3_client), manifest["bucket"],
        _view_key(manifest["prefix"], manifest["generation"], kind, name), last_at,
    )
    try:
        view = json.loads(gzip.decompress(raw))
    except (OSError, EOFError, ValueError, RecursionError):
        raise ViewUnavailable(REASON_UNEXPECTED_SHAPE, last_at) from None
    if (
        not isinstance(view, dict)
        or view.get("schemaVersion") != VIEWS_SCHEMA_VERSION
        or view.get("kind") != kind
        or view.get("generation") != manifest["generation"]
        or not _is_int(view.get("windowMonths"))
        or view["windowMonths"] != manifest["windowMonths"]
        or view.get("scope") != scope
    ):
        raise ViewUnavailable(REASON_UNEXPECTED_SHAPE, last_at)
    return view
