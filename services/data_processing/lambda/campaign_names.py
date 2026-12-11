# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Which campaign names the telemetry pipeline keeps, and which ``POST /campaigns`` accepts.

``CampaignSyncProcessor`` sends a campaign row's ``campaignName`` to the vehicle as the
FleetWise ``campaignSyncId``, and Flink ``TelemetryDataProcessor`` sorts each frame by that
name:

* ``TELEMETRY_TABLE_CAMPAIGN_PREFIXES``: written to ``cms-{stage}-storage-telemetry``.
* ``ROUTED_CAMPAIGN_PREFIXES``: kept out of that table on purpose because another processor
  reads them (``cms-safety-*``: SafetyProcessor; ``uds-dtc-*``: MaintenanceProcessor).
* Any other name: dropped, and since 2026-11-08 reported (WARN line, the
  ``UnknownCampaignFramesDropped`` metric and its alarm). Before that a new name lost every row
  silently (issue ``2026-11-07-live-tier-fwe-telemetry-rows-dropped``).

The two tuples are copies of the Java lists in
``modules/flink/src/main/java/com/cms/telemetry/TelemetryDataProcessor.java``;
``services/data_processing/tests/test_campaign_names.py`` reads that file and fails if they
differ.

``create_name_error`` is the rule ``POST /campaigns`` applies (issue
``2026-11-08-flink-unknown-campaign-drops-silent``): the API refuses a campaign whose frames no
processor would keep. A campaign without ``eventRef`` must start with a telemetry-table prefix;
one with ``eventRef`` (the CMS UI wizard's safety campaign) may also start with ``cms-safety-``.
``uds-dtc-*`` stays seed-only: the API can't write the ``signalsToFetch`` a UDS campaign needs
(``deployment/scripts/seed_uds_dtc_template.py`` does).

Stdlib only, no I/O at import: the parity test imports it without AWS.
"""
from __future__ import annotations

TELEMETRY_TABLE_CAMPAIGN_PREFIXES: tuple[str, ...] = (
    "cms-fleet-telemetry",
    "cms-fleet-gps",
    "cms-live-vehicle-signals",
)

ROUTED_CAMPAIGN_PREFIXES: tuple[str, ...] = (
    "cms-safety-",
    "uds-dtc-",
)

SAFETY_CAMPAIGN_PREFIX = "cms-safety-"

# A sync ID is ``name@`` + 12 hex characters, stored bounded to 200 characters (DynamoSyncStatusSink). 128 keeps the
# whole ID under that bound with room to spare (review G3 c2).
MAX_NAME_LENGTH = 128


def keeps_in_telemetry_table(name: str) -> bool:
    """True when Flink writes this campaign's frames to the telemetry table."""
    return isinstance(name, str) and name.startswith(TELEMETRY_TABLE_CAMPAIGN_PREFIXES)


def create_name_error(name, has_event_ref: bool) -> str | None:
    """Why ``POST /campaigns`` refuses this name, or ``None`` when it accepts it.

    ``name`` is the request's ``campaignName``; the caller has already refused a missing one.
    ``has_event_ref`` is whether the request carries an ``eventRef``.
    """
    if not isinstance(name, str):
        return "campaignName must be a string"
    if "@" in name:
        return "campaignName must not contain '@': it is reserved as the sync-ID separator"
    if len(name.encode("utf-16-le")) // 2 > MAX_NAME_LENGTH:  # UTF-16 units, as Java's String.length() counts
        return f"campaignName must be at most {MAX_NAME_LENGTH} characters (it is part of every sync ID)"
    if keeps_in_telemetry_table(name):
        return None
    if has_event_ref and name.startswith(SAFETY_CAMPAIGN_PREFIX):
        return None
    kept = ", ".join(TELEMETRY_TABLE_CAMPAIGN_PREFIXES)
    if has_event_ref:
        return (
            f"campaignName must start with {SAFETY_CAMPAIGN_PREFIX} or one of {kept}: "
            "the telemetry pipeline drops the frames of any other campaign name"
        )
    return (
        f"campaignName must start with one of {kept}: the telemetry pipeline stores "
        "frames only for these names and drops any other campaign's frames"
    )
