"""Shared helper for classifying a vehicle item's data source.

WHY THIS MODULE EXISTS
----------------------
``commands_lambda._get_vehicle_data_source`` used to return ``'vehicle-telemetry'``
both when the ``dataSource`` attribute was absent/unrecognised **and** when the
DynamoDB read threw an exception (e.g. a table throttle).  The first case defaulted
open every vehicle with a stale item; the second opened the gate on any transient
read error.  Both are fail-open paths on a security gate, which is the wrong failure
mode.

This module centralises the classification logic so that:

1. The gate inside ``commands_lambda`` can delegate here without duplicating the
   predicate.
2. A second, inlined copy in ``modules/cms_ui/source/handlers/main_api/index.py``
   (``_classify_vehicle``) is covered by the drift guard in
   ``services/_shared/tests/test_vehicle_data_source.py``, which compares the two
   copies' closed sets and will fail if they diverge.

See spec ``2026-09-29-dtc-clear-and-injection-truth-model`` § Fix Group 15, task 15.1.

CLASSIFICATION RULES (dual-read, in precedence order)
------------------------------------------------------
1. ``dataSource`` in {``cloud-telemetry``, ``cloud-oem1``}           → ``'cloud'``
2. ``dataSource`` in {``vehicle-telemetry``, ``onboard-fwe``}        → ``'vehicle'``
3. ``dataSource`` absent, ``oem_source == 'oem1'``                   → ``'cloud'``
   (legacy OEM1 vehicles enrolled before the dataSource field was added)
4. Otherwise                                                          → ``None``
   (absent/unrecognised — the caller MUST fail closed)
"""
from __future__ import annotations

# These sets MUST agree with main_api/index.py's ``_is_cloud_telemetry`` and
# ``_VALID_DATA_SOURCES``.  The drift guard in
# services/_shared/tests/test_vehicle_data_source.py enforces this.
CLOUD_DATA_SOURCES: frozenset[str] = frozenset({"cloud-telemetry", "cloud-oem1"})
VEHICLE_DATA_SOURCES: frozenset[str] = frozenset({"vehicle-telemetry", "onboard-fwe"})


def classify_vehicle_data_source(item: dict) -> str | None:
    """Classify a vehicle DynamoDB item as ``'cloud'``, ``'vehicle'``, or ``None``.

    ``None`` means absent or unrecognised — the caller MUST treat this as a
    fail-closed condition and refuse the operation rather than defaulting to
    either classification.

    Args:
        item: a vehicle DynamoDB item as returned by boto3's resource API
              (native Python types, not the low-level ``{'S': ...}`` format).

    Returns:
        ``'cloud'`` — fault status is owned by an upstream OEM feed; an out-of-band
            attested clear is not valid.
        ``'vehicle'`` — fault status is owned by the vehicle's ECUs; an attested
            clear is valid.
        ``None`` — classification cannot be determined; the caller must fail closed.
    """
    data_source = item.get("dataSource")

    if data_source in CLOUD_DATA_SOURCES:
        return "cloud"

    if data_source in VEHICLE_DATA_SOURCES:
        return "vehicle"

    # Dual-read: a vehicle enrolled before the ``dataSource`` attribute was added
    # may carry a legacy ``oem_source`` attribute that identifies it as OEM1.
    if data_source is None and item.get("oem_source") == "oem1":
        return "cloud"

    # Absent without a recognisable legacy hint, or an unrecognised enum value.
    # The caller must fail closed — returning a default here is the fail-open
    # pattern this module exists to eliminate.
    return None
