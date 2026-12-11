# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The live tier's campaign name must pass Flink's telemetry-table filter.

``CampaignSyncProcessor`` sends a campaign row's ``campaignName`` as the FleetWise
``campaignSyncId``, and ``TelemetryDataProcessor.keepForTelemetryTable`` writes a
FleetWise frame to ``cms-{stage}-storage-telemetry`` only when that id starts with an
entry of ``TELEMETRY_TABLE_CAMPAIGN_PREFIXES``. When the live campaign was created under a
name the list did not hold, every live-tier FleetWise frame was dropped for weeks
(issue ``2026-11-07-live-tier-fwe-telemetry-rows-dropped``). Renaming
``live_vehicle_campaign.CAMPAIGN_NAME`` without the Java list now fails here.

The Java list is read from source, so this test needs no JVM.
"""
from __future__ import annotations

import importlib
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_SCRIPTS))
_JAVA = os.path.join(
    _REPO, "modules", "flink", "src", "main", "java", "com", "cms", "telemetry",
    "TelemetryDataProcessor.java",
)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)


def _java_prefixes() -> list[str]:
    src = open(_JAVA, encoding="utf-8").read()
    m = re.search(
        r"TELEMETRY_TABLE_CAMPAIGN_PREFIXES\s*=\s*List\.of\((?P<body>[^;]*?)\)\s*;", src, re.S,
    )
    assert m, "TELEMETRY_TABLE_CAMPAIGN_PREFIXES = List.of(...) not found in TelemetryDataProcessor.java"
    body = re.sub(r"//[^\n]*", "", m.group("body"))
    prefixes = re.findall(r'"([^"\\]*)"', body)
    assert prefixes, "no string literals in TELEMETRY_TABLE_CAMPAIGN_PREFIXES"
    return prefixes


def _kept(campaign_sync_id: str) -> bool:
    return any(campaign_sync_id.startswith(p) for p in _java_prefixes())


def test_live_campaign_name_passes_the_flink_filter():
    live = importlib.import_module("live_vehicle_campaign")
    assert _kept(live.CAMPAIGN_NAME), (
        f"live_vehicle_campaign.CAMPAIGN_NAME {live.CAMPAIGN_NAME!r} matches no "
        f"TELEMETRY_TABLE_CAMPAIGN_PREFIXES entry {_java_prefixes()!r}: every live-tier "
        "FleetWise frame would be dropped from the telemetry table"
    )


def test_live_campaign_items_use_that_name():
    """The item the script writes carries CAMPAIGN_NAME, the value Flink sees."""
    live = importlib.import_module("live_vehicle_campaign")
    item = live._campaign_item("MRDAZ01S0PC00G16K", "MRDAZ01S0PC00G16K", "demo-lastmile-delivery",
                               "staging", [1, 2])
    assert item["campaignName"] == live.CAMPAIGN_NAME
    assert _kept(item["campaignName"])
    assert item["collectionScheme"]["type"].upper().startswith("TIME"), item["collectionScheme"]


def test_safety_campaigns_still_fail_the_filter():
    for name in ("cms-safety-harsh-braking", "cms-safety-speeding", "uds-dtc-polling"):
        assert not _kept(name), name


def test_main_wires_the_filter_in_front_of_the_ddb_sink():
    """The unit-tested filter is the one the job runs: the DynamoDB sink hangs off the stream
    filtered by ``TelemetryTableFilter`` (which keeps what ``keepForTelemetryTable`` keeps and
    reports unknown campaigns), and no other filter or sink is added."""
    src = open(_JAVA, encoding="utf-8").read()
    main = src[src.index("public static void main("):src.index("env.execute(")]
    m = re.search(
        r"DataStream<String>\s+(?P<var>\w+)\s*=\s*stream\.filter\(\s*"
        r"new\s+TelemetryTableFilter\(\s*\)\s*\)",
        main,
    )
    assert m, "main() must filter the Kafka stream with new TelemetryTableFilter()"
    sinks = re.findall(r"(\w+)\.addSink\(", main)
    assert sinks == [m.group("var")], sinks
    assert main.count(".filter(") == 1
    # The filter's keep decision is classify's KEEP, the same rule keepForTelemetryTable states.
    flt = src[src.index("static final class TelemetryTableFilter"):]
    flt = flt[:flt.index("\n    }\n")]
    assert "return v.outcome == Outcome.KEEP;" in flt, flt
    assert "return classify(json).outcome == Outcome.KEEP;" in src
