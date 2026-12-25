"""
source_dispatch.py — pure dispatch from product source → query descriptor.

No I/O, no boto3, no os.environ. The caller resolves the returned keys.

D8 (2026-09-12): Collapses the previous two parallel maps (_SOURCE_TO_ENV,
_SOURCE_TO_KEY_FIELD) into one descriptor per source, carrying env_var,
key_field, index_name, sort_key, and sort_key_kind. Adding a new source now
requires ONE place, so a partially-specified source is a construction-time
error rather than a runtime ValidationException. The two thin-wrapper
functions (resolve_source_table / resolve_source_key_field) are retained
unchanged so existing callers and tests keep passing without modification.
"""

from __future__ import annotations

from typing import Literal, NamedTuple


class UnknownSourceError(Exception):
    """Raised when a product's 'source' value has no known table mapping."""


class SourceDescriptor(NamedTuple):
    """All the query-time information needed for a single data source.

    Fields
    ------
    env_var       : Name of the env var that holds the DynamoDB table name.
    key_field     : Partition-key attribute name used in KeyConditionExpression.
    index_name    : GSI name to pass as ``IndexName``, or ``None`` for a
                    base-table query.
    sort_key      : Sort-key attribute name (e.g. ``"timestamp"``).
    sort_key_kind : ``"epoch_ms"`` when the sort key is a 13-digit epoch-ms
                    NUMBER (same semantics as the telemetry table); ``"iso8601"``
                    for a string sort key.  Callers that need to apply a ``since``
                    filter dispatch on this field.
    required_record_maps : Attributes every served row must carry as a map.
                    This is the record format the source's products promise
                    subscribers. A row without them is withheld and reported, not
                    served. Empty means the source declares no record format.
                    See ``row_conforms`` and
                    ``issues/2026-09-30-cs-feed-rejected-onboard-vehicle-in-scope/``.
    """

    env_var: str
    key_field: str
    index_name: str | None
    sort_key: str
    sort_key_kind: Literal["epoch_ms", "iso8601"]
    required_record_maps: tuple[str, ...] = ()
    #: For a source whose rows may be stored flat (readings at the top level):
    #: the attributes that describe the record rather than measure the vehicle.
    #: ``to_record_format`` keeps these at the top level and puts every other
    #: attribute under the single ``required_record_maps`` key. ``None`` means
    #: rows are served only as stored.
    flat_row_envelope: frozenset[str] | None = None


# ---------------------------------------------------------------------------
# Per-source descriptors (the single source of truth for dispatch)
# ---------------------------------------------------------------------------
#
# Verified live before encoding:
#
# telemetry — cms-staging-storage-telemetry
#   base-table query, PK=vehicleId (NUMBER sort key `timestamp`, epoch-ms)
#
# diagnostics — cms-staging-storage-maintenance-alerts (T4.1)
#   GSI vehicleId-timestamp-index, PK=vehicleId, SK=timestamp (NUMBER, epoch-ms)
#   Base table PK is alertId; the records handler MUST use the GSI.
#   vehicleId column holds BOTH raw VINs (e.g. "1FTBR3X86LKA47666") and
#   vehicleIds (e.g. "MRDN0000000000014") — see D8 / the coder must handle both.
#
# charging — cms-staging-storage-charging-sessions (T4.2)
#   base-table query, PK=vehicleId (STRING sort key `sessionStartTime`, ISO-8601)
#   Verified live: MRDCW01H8PC00V7RD rows carry keys like "2025-01-15T10:30:00+00:00".
#   No GSI needed — the PK is the vehicleId directly.
#
# "cs-meridian" REMOVED 2026-09-19 — was the side-loading Pattern-2 pipeline
# (spec 2026-09-11-cms-cs-meridian-ingestion), which wrote directly into
# cms-storage-telemetry, bypassing the trip/safety/maintenance/geofence
# Flink chain entirely (docs/data-products-design.md §6.3 "No side-loading").
# The correct Meridian pipeline reaches CMS canonical via Kafka
# (cs-product-meridian-ev -> OEMTelemetryProcessor -> cms-telemetry-
# preprocessed) and needs no entry here — subscription_records never reads
# that path; OEMTelemetryProcessor does, independently of this dispatch
# table. If a product's `source` field is ever `cs-meridian` again after
# this removal, resolve_source_descriptor correctly raises
# UnknownSourceError rather than silently misrouting.
#
# telemetry — record format (2026-09-30)
#   `telemetry-hifi-v1` records carry their readings in a `signals` map; that is
#   the shape CMS's consumer contracted against (`connected_services_proxy.py`
#   `_RECORD_REQUIRED_KEYS`). The canonical table ALSO holds flat rows from
#   other writers: FWE onboard rows (`door_*`, `lat`, `lng`, `decoderManifest`)
#   and OEM1 offboard rows (`speed`, `engineRPM`, `heading`). On staging
#   2026-09-30, 37 of the 38 offboard vehicles with telemetry had ONLY flat
#   rows. Serving them verbatim is how one enrolled vehicle blanked every
#   vehicle's card (issues/2026-09-30-cs-feed-rejected-onboard-vehicle-in-scope/).
#
_SOURCES: dict[str, SourceDescriptor] = {
    "telemetry": SourceDescriptor(
        env_var="TELEMETRY_TABLE_NAME",
        key_field="vehicleId",
        index_name=None,
        sort_key="timestamp",
        sort_key_kind="epoch_ms",
        required_record_maps=("signals",),
        # Live-tier (FWE onboard) and cloud-telemetry rows are stored flat; they are
        # wrapped into `signals` at delivery (spec 2026-11-09-cs-data-products 4b,
        # decisions.md 2026-11-10 ~18:47Z). The CMS consumer requires `vin`,
        # `signals` (object) and `timestamp` (connected_services_proxy.py
        # _RECORD_REQUIRED_KEYS); `vin` is set by the records handler.
        flat_row_envelope=frozenset({
            "vin", "vehicleId", "timestamp", "tripId", "source", "messageType",
            "decoderManifest", "campaignSyncId", "dataSourceRoute", "oem",
            "fleetId", "driverId", "ttl",
        }),
    ),
    "diagnostics": SourceDescriptor(
        env_var="MAINTENANCE_ALERTS_TABLE_NAME",
        key_field="vehicleId",
        index_name="vehicleId-timestamp-index",
        sort_key="timestamp",
        sort_key_kind="epoch_ms",
    ),
    "charging": SourceDescriptor(
        env_var="CHARGING_SESSIONS_TABLE_NAME",
        key_field="vehicleId",
        index_name=None,
        sort_key="sessionStartTime",
        sort_key_kind="iso8601",
    ),
    # safety — cms-{stage}-storage-safety-events (spec 2026-11-09-cs-data-products Q3)
    #   GSI vehicleId-timestamp-index, PK=vehicleId, SK=timestamp (NUMBER, epoch-ms)
    #   Rows carry driverId and fleetId — projected away by catalog.project_record per Q4.
    "safety": SourceDescriptor(
        env_var="SAFETY_EVENTS_TABLE_NAME",
        key_field="vehicleId",
        index_name="vehicleId-timestamp-index",
        sort_key="timestamp",
        sort_key_kind="epoch_ms",
    ),
}


# ---------------------------------------------------------------------------
# Primary API
# ---------------------------------------------------------------------------

def resolve_source_descriptor(product: dict) -> SourceDescriptor:
    """Return the full query descriptor for *product*'s source.

    Args:
        product: A dict that must contain a ``source`` key.

    Returns:
        ``SourceDescriptor`` for that source.

    Raises:
        UnknownSourceError: If the ``source`` key is absent or its value is
                            not a recognised source identifier.
    """
    source = product.get("source")
    if source is None:
        raise UnknownSourceError(
            f"product is missing the 'source' key: {product!r}"
        )
    descriptor = _SOURCES.get(source)
    if descriptor is None:
        raise UnknownSourceError(
            f"unknown product source {source!r}; "
            f"known sources: {list(_SOURCES)}"
        )
    return descriptor


def row_conforms(descriptor: SourceDescriptor, row: dict) -> bool:
    """True when *row* is in the record format *descriptor*'s source promises.

    Every attribute in ``descriptor.required_record_maps`` must be present and a
    map. A source with no declared format accepts every row.
    """
    return all(isinstance(row.get(key), dict) for key in descriptor.required_record_maps)


def to_record_format(descriptor: SourceDescriptor, row: dict) -> dict:
    """*row* in the record format the source promises, when it can be put in it.

    A row already carrying its ``required_record_maps`` key, or a source without a
    ``flat_row_envelope``, is returned unchanged. A flat row (no such key at all)
    is returned as its envelope attributes plus one map holding every other
    attribute under their stored names. A flat row with no attribute outside the
    envelope, or a row whose map key holds something other than a map, is returned
    unchanged, so ``row_conforms`` still withholds it. The row is never mutated.
    """
    envelope = descriptor.flat_row_envelope
    if envelope is None or len(descriptor.required_record_maps) != 1:
        return row
    (map_key,) = descriptor.required_record_maps
    if map_key in row:
        return row
    readings = {k: v for k, v in row.items() if k not in envelope}
    if not readings:
        return row
    out = {k: v for k, v in row.items() if k in envelope}
    out[map_key] = readings
    return out


# ---------------------------------------------------------------------------
# Thin wrappers — retained for backward compatibility with existing callers
# ---------------------------------------------------------------------------
#
# These wrappers keep the single-value API that the records handler + all
# current tests use. Meridian's own tests call ``resolve_source_key_field``
# directly, and the sync-guard test in test_source_dispatch.py checks that
# every source has BOTH an env var and a key field — both still pass because
# the descriptor contains both fields by construction.

def resolve_source_table(product: dict) -> str:
    """Return the env-var name that holds the DynamoDB table for *product*.

    Thin wrapper over `resolve_source_descriptor` retained so existing callers
    (subscription_records handler, subscription_records tests) keep working
    unchanged.

    Raises:
        UnknownSourceError: propagated from ``resolve_source_descriptor``.
    """
    return resolve_source_descriptor(product).env_var


def resolve_source_key_field(product: dict) -> str:
    """Return the DynamoDB partition-key field name for *product*'s source.

    Thin wrapper over `resolve_source_descriptor`. Callers building a
    ``KeyConditionExpression`` must use this value to name the key attribute.

    Raises:
        UnknownSourceError: propagated from ``resolve_source_descriptor``.
    """
    return resolve_source_descriptor(product).key_field
