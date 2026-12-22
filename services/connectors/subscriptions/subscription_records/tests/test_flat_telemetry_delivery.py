# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Flat telemetry rows are delivered under `telemetry-hifi-v1`'s format (spec 2026-11-09-cs-data-products 4b).

Live-tier (FWE onboard) and cloud-telemetry rows are stored flat: readings at the top level, no
`signals` map. Before 4b the producer withheld every one as `not_in_product_format`
(issues/2026-09-30-cs-feed-rejected-onboard-vehicle-in-scope/). `_lib/source_dispatch.to_record_format`
now wraps a flat row's readings into `signals` at delivery, keeping the record envelope (`vehicleId`,
`timestamp`, `tripId`, `source`, ...) at the top level.

The fixtures are real rows captured from `cms-staging-storage-telemetry` on 2026-11-10
(`fixtures/telemetry_row_*.json`). The contract is CMS's consumer:
`modules/cms_ui/source/handlers/main_api/connected_services_proxy.py` (`_RECORD_REQUIRED_KEYS`,
`validate_records_shape`), loaded from the repo and run on the producer's real response, so the check
is the consumer's code, not a copy of it.

Mutants: `.kiro/specs/2026-11-09-cs-data-products/mutants/run_flat_telemetry_mutants.py` (results in
tasks.md 4b.1).
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from decimal import Decimal
from unittest.mock import patch

import pytest
from boto3.dynamodb.types import TypeDeserializer

from _lib.source_dispatch import resolve_source_descriptor, row_conforms, to_record_format
from subscription_records import handler
from subscription_records.tests.test_handler import _Harness, _body, _event, _row

_HERE = os.path.dirname(__file__)
_REPO = os.path.abspath(os.path.join(_HERE, "..", "..", "..", "..", ".."))
_PROXY = os.path.join(_REPO, "modules", "cms_ui", "source", "handlers", "main_api",
                      "connected_services_proxy.py")
_DESCRIPTOR = resolve_source_descriptor({"source": "telemetry"})


def _fixture(name: str, renames: "dict[str, str] | None" = None) -> dict:
    with open(os.path.join(_HERE, "fixtures", name)) as fh:
        raw = json.load(fh)["item"]
    des = TypeDeserializer()
    renames = renames or {}
    return {renames.get(k, k): des.deserialize(v) for k, v in raw.items()}


#: VSS 6.1 (3D.2c, D-10): the live-tier capture is pre-rename and stays byte-identical. FleetWise
#: rows are now stored under the catalog's emitted names, so the capture's retired json_fields are
#: renamed at load time (retired -> emitted, for the names in this capture).
_FWE_RETIRED_TO_EMITTED = {
    "bodyTrunkLocked": "trunk_lock",
    "powertrainEVStateOfCharge": "ev_soc",
    "powertrainEngineCoolantTemp": "coolant_temp",
    "powertrainOdometer": "odometer",
    "tiresFLPressure": "tire_pressure_fl", "tiresFRPressure": "tire_pressure_fr",
    "tiresRLPressure": "tire_pressure_rl", "tiresRRPressure": "tire_pressure_rr",
    "tiresFLTreadDepth": "tire_tread_fl", "tiresFRTreadDepth": "tire_tread_fr",
    "tiresRLTreadDepth": "tire_tread_rl", "tiresRRTreadDepth": "tire_tread_rr",
}

FWE = _fixture("telemetry_row_live_tier_fwe.json", _FWE_RETIRED_TO_EMITTED)
CLOUD = _fixture("telemetry_row_cloud.json")
#: As OEM1 offboard rows were stored (issue 2026-09-30): no OEM1 rows remain on staging.
OEM1 = {"vehicleId": "1FDBF6PG2RKA97292", "timestamp": Decimal(1780936892712), "speed": Decimal(42),
        "engineRPM": Decimal(1800), "heading": Decimal(270), "oem": "oem1", "source": "oem1"}
ENVELOPE_ONLY = {"vehicleId": "MRDAZ01S0RC01ACSX", "timestamp": Decimal(1794336213571),
                 "source": "fleetwise", "messageType": "HEARTBEAT"}


def _proxy():
    assert os.path.exists(_PROXY), f"CMS consumer contract not found at {_PROXY}"
    name = "cms_connected_services_proxy"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, _PROXY)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod  # dataclasses resolve their module through sys.modules
        spec.loader.exec_module(mod)
    return sys.modules[name]


# ---------------------------------------------------------------- the wrap itself

class TestToRecordFormat:
    def test_envelope_is_exactly_the_record_attributes(self):
        """Pinned exactly (review c4b-1 S1): a name dropped from the envelope becomes a reading and
        is served inside `signals`. `fleetId`/`driverId` are stripped at every depth by
        `project_record` as well (row "Nested ids in signals"), so this pin is what keeps them out
        of `signals` on wrapped rows in the first place."""
        assert _DESCRIPTOR.flat_row_envelope == frozenset({
            "vin", "vehicleId", "timestamp", "tripId", "source", "messageType", "decoderManifest",
            "campaignSyncId", "dataSourceRoute", "oem", "fleetId", "driverId", "ttl"})

    @pytest.mark.parametrize("row", [FWE, CLOUD, OEM1], ids=["live-tier-fwe", "cloud", "oem1"])
    def test_flat_row_becomes_envelope_plus_signals(self, row):
        out = to_record_format(_DESCRIPTOR, row)
        assert row_conforms(_DESCRIPTOR, out)
        envelope = _DESCRIPTOR.flat_row_envelope
        assert set(out) - {"signals"} == set(row) & envelope
        assert set(out["signals"]) == set(row) - envelope
        assert not set(out["signals"]) & envelope, "no envelope attribute is a reading"
        for k, v in row.items():  # lossless: every stored value is served once
            assert (out[k] if k in envelope else out["signals"][k]) == v
        assert "signals" not in row, "the stored row is not mutated"

    def test_live_tier_readings_and_envelope_land_where_the_consumer_reads_them(self):
        out = to_record_format(_DESCRIPTOR, FWE)
        assert {"lat", "lng", "speed", "ev_soc", "door_frontleft_open"} <= set(out["signals"])
        assert {"vehicleId", "timestamp", "source", "messageType", "decoderManifest"} <= set(out)

    def test_cloud_row_keeps_driver_and_trip_in_the_envelope(self):
        out = to_record_format(_DESCRIPTOR, CLOUD)
        assert {"driverId", "tripId", "vin"} <= set(out) and not {"driverId", "tripId"} & set(out["signals"])

    def test_row_in_format_is_returned_unchanged(self):
        row = {"vehicleId": "V", "timestamp": Decimal(1), "signals": {"speed": Decimal(3)}, "speed": Decimal(9)}
        assert to_record_format(_DESCRIPTOR, row) is row

    def test_envelope_only_row_stays_unformattable(self):
        out = to_record_format(_DESCRIPTOR, ENVELOPE_ONLY)
        assert out is ENVELOPE_ONLY and not row_conforms(_DESCRIPTOR, out)

    def test_non_map_signals_is_not_rewrapped(self):
        row = {"vehicleId": "V", "timestamp": Decimal(1), "signals": "corrupt", "speed": Decimal(3)}
        out = to_record_format(_DESCRIPTOR, row)
        assert out is row and not row_conforms(_DESCRIPTOR, out)

    def test_sources_without_an_envelope_are_untouched(self):
        charging = resolve_source_descriptor({"source": "charging"})
        row = {"vehicleId": "V", "sessionStartTime": "2026-11-10T00:00:00Z", "kwh": Decimal(5)}
        assert to_record_format(charging, row) is row


# ------------------------------------------------- end to end, through CMS's consumer

def _pull(rows_by_vehicle: dict) -> dict:
    scope = set(rows_by_vehicle)
    h = _Harness(row=_row(scope=scope), vin_map={v: v for v in scope}, telemetry=rows_by_vehicle)
    with patch.object(handler, "_get_ddb_resource", return_value=h.resource):
        resp = handler.records_handler(_event(), None)
    assert resp["statusCode"] == 200, _body(resp)
    return _body(resp)


class TestDeliveredThroughTheConsumerContract:
    def test_live_tier_cloud_and_oem1_rows_pass_the_cms_proxy(self):
        rows = {FWE["vehicleId"]: [dict(FWE)], CLOUD["vehicleId"]: [dict(CLOUD)], OEM1["vehicleId"]: [dict(OEM1)]}
        body = _pull(rows)
        assert body["withheld"] == []
        assert {r["vin"] for r in body["records"]} == set(rows)
        served = _proxy().validate_records_shape(body)
        assert served["withheld"] == [], "CMS dropped a record as unreadable"
        assert served["count"] == len(rows)
        for rec in served["records"]:
            assert isinstance(rec["signals"], dict) and rec["signals"]
            assert int(rec["timestamp"]) > 10**12  # epoch ms, as the consumer documents

    def test_unformattable_row_is_withheld_beside_a_delivered_one(self):
        body = _pull({FWE["vehicleId"]: [dict(FWE), dict(ENVELOPE_ONLY, timestamp=Decimal(1794336213000))]})
        assert len(body["records"]) == 1
        assert body["withheld"] == [{"vin": FWE["vehicleId"], "vehicleId": FWE["vehicleId"],
                                     "count": 1, "reason": "not_in_product_format"}]
        assert _proxy().validate_records_shape(body)["count"] == 1

    def test_ids_a_producer_nests_in_signals_are_not_delivered(self):
        """Row "Nested ids in signals": a row already in format whose `signals` carries the ids."""
        vid = FWE["vehicleId"]
        nested = {"vehicleId": vid, "timestamp": Decimal(1794336213571), "source": "fleetwise",
                  "signals": {"speed": Decimal(42), "fleetId": "fleet-demo-1", "driverId": "drv-17"}}
        body = _pull({vid: [nested]})
        assert body["count"] == 1 and body["withheld"] == []
        assert body["records"][0]["signals"] == {"speed": 42}
        assert "fleet-demo-1" not in json.dumps(body) and "drv-17" not in json.dumps(body)


# ------------------------------------------------------------------ response size

class TestResponseFitsLambdasCap:
    @staticmethod
    def _invoke(scope_rows: dict, limit: int = 1000):
        scope = set(scope_rows)
        h = _Harness(row=_row(scope=scope), vin_map={v: v for v in scope}, telemetry=scope_rows)
        with patch.object(handler, "_get_ddb_resource", return_value=h.resource):
            resp = handler.records_handler(_event(query={"limit": str(limit)}), None)
        assert resp["statusCode"] == 200
        return resp, h

    def test_full_limit_pull_of_fuller_cloud_rows_fits_the_lambda_payload_cap(self):
        """Review c4b-1 W2 / c4b-2 S1: real cloud rows with 15 readings at full float precision come
        to ~6.32 MB for 1,000 records without a budget. The Lambda payload (the proxy return value,
        body escaped again) must stay under 6,291,456 bytes; records stop like they stop at `limit`."""
        vid = CLOUD["vehicleId"]
        flags = [k for k, v in CLOUD.items() if isinstance(v, Decimal) and v in (0, 1)][:15]
        fuller = dict(CLOUD, **{k: Decimal("31.967829307599466") for k in flags})
        rows = [dict(fuller, timestamp=Decimal(1794336213571 - i)) for i in range(1000)]
        resp, _ = self._invoke({vid: rows})
        assert len(json.dumps(resp)) < 6_291_456
        body = _body(resp)
        assert 0 < body["count"] < 1000 and body["count"] == len(body["records"])
        assert body["truncated"] is True, "a budget cut must be told to the client"
        assert [int(r["timestamp"]) for r in body["records"]] == \
            [int(r["timestamp"]) for r in rows[:body["count"]]], "the newest records, in order"

    def test_no_later_vin_is_read_or_served_after_the_cut(self):
        """Review c4b-2 W: budget spent in the first VIN (sorted): the second is neither queried nor served."""
        a, b = sorted([FWE["vehicleId"], OEM1["vehicleId"]])
        rows = {v: [dict(FWE if v == FWE["vehicleId"] else OEM1, timestamp=Decimal(1794336213571 - i))
                    for i in range(5)] for v in (a, b)}
        one = len(json.dumps(to_record_format(_DESCRIPTOR, rows[a][0]), default=handler._json_default)) + 40
        with patch.object(handler, "_MAX_BODY_BYTES", one * 3):
            resp, h = self._invoke(rows)
        body = _body(resp)
        assert {r["vin"] for r in body["records"]} == {a} and 0 < body["count"] < 5
        assert body["truncated"] is True
        assert h.telemetry.query.call_count == 1, "the second VIN must not be queried"

    def test_delivery_stops_at_the_first_row_that_does_not_fit(self):
        """Review c4b-2 W: a VIN whose rows go large then small: no smaller, older row after the cut."""
        vid = CLOUD["vehicleId"]
        big = [dict(CLOUD, timestamp=Decimal(1794336213571 - i)) for i in range(2)]
        small = [dict(OEM1, vehicleId=vid, timestamp=Decimal(1794336213000 - i)) for i in range(5)]
        one_big = len(json.dumps(to_record_format(_DESCRIPTOR, big[0]), default=handler._json_default)) + 10
        with patch.object(handler, "_MAX_BODY_BYTES", int(one_big * 1.5)):
            resp, _ = self._invoke({vid: big + small})
        body = _body(resp)
        assert [int(r["timestamp"]) for r in body["records"]] == [int(big[0]["timestamp"])]
        assert body["truncated"] is True

    @pytest.mark.parametrize("limit", [3, 10], ids=["limit-stop", "all-rows"])
    def test_no_budget_cut_reads_truncated_false(self, limit):
        """Row "Records budget cut signal": `truncated` is a bool on every 200, false unless the
        byte budget stopped the pull (a `limit` stop is `count == limit`, not a truncation)."""
        vid = FWE["vehicleId"]
        rows = [dict(FWE, timestamp=Decimal(1794336213571 - i)) for i in range(5)]
        resp, _ = self._invoke({vid: rows}, limit=limit)
        body = _body(resp)
        assert body["count"] == min(limit, 5)
        assert body["truncated"] is False

    def test_empty_scope_reads_truncated_false(self):
        h = _Harness(row=_row(scope=set()), vin_map={}, telemetry={})
        with patch.object(handler, "_get_ddb_resource", return_value=h.resource):
            body = _body(handler.records_handler(_event(), None))
        assert body["count"] == 0 and body["truncated"] is False
