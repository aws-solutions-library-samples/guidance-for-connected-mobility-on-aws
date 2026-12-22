# SPDX-License-Identifier: Apache-2.0
"""Critical-event forwarder: EP#/OPEN filter, exact payload keyed by vehicleId, partial batch response."""
from __future__ import annotations

import json

from services.ota.control_publisher import MskPublisher
from services.ota_ce_forwarder import handler as fwd


def _rec(seq, event="INSERT", episode_key="EP#BRAKE_FAIL#1700000000000", status="OPEN", vehicle_id="VIN-T-0001",
         alert_code="BRAKE_FAIL", opened="1700000000000", extra=None):
    image = {"vehicleId": {"S": vehicle_id}, "episodeKey": {"S": episode_key}, "status": {"S": status},
             "alertCode": {"S": alert_code}, "openedAtCarMs": {"N": opened}, "notified": {"BOOL": False}}
    image = {k: v for k, v in image.items() if next(iter(v.values())) is not None}
    image.update(extra or {})
    dynamodb = {"SequenceNumber": seq, "Keys": {"vehicleId": {"S": vehicle_id}, "episodeKey": {"S": episode_key}}}
    if event != "REMOVE":
        dynamodb["NewImage"] = image
    return {"eventName": event, "dynamodb": dynamodb}


class FakePublisher:
    def __init__(self, fail_keys=()):
        self.sent = []
        self.fail_keys = set(fail_keys)

    def send(self, key, payload):
        if key in self.fail_keys:
            raise RuntimeError("KafkaTimeoutError")
        self.sent.append((key, payload))


def test_forwards_open_episode_with_exact_payload_keyed_by_vehicle():
    pub = FakePublisher()
    out = fwd.handler({"Records": [_rec("1"), _rec("2", event="MODIFY", vehicle_id="VIN-T-0002",
                                                   alert_code="OIL_PRESSURE", opened="1700000000500")]},
                      None, publisher=pub)
    assert out == {"batchItemFailures": []}
    assert pub.sent == [
        ("VIN-T-0001", {"vehicleId": "VIN-T-0001", "alertCode": "BRAKE_FAIL", "openedAtCarMs": 1700000000000,
                        "episodeKey": "EP#BRAKE_FAIL#1700000000000"}),
        ("VIN-T-0002", {"vehicleId": "VIN-T-0002", "alertCode": "OIL_PRESSURE", "openedAtCarMs": 1700000000500,
                        "episodeKey": "EP#BRAKE_FAIL#1700000000000"}),
    ]


def test_filters_closed_non_episode_and_remove_records():
    pub = FakePublisher()
    records = [
        _rec("1", status="CLOSED"),
        _rec("2", episode_key="HISTORY#BRAKE_FAIL#1"),
        _rec("3", episode_key="OPEN#BRAKE_FAIL"),
        _rec("4", episode_key="COV#2026-12-10"),
        _rec("5", event="REMOVE"),
        _rec("6", episode_key="XEP#BRAKE_FAIL#1"),
    ]
    out = fwd.handler({"Records": records}, None, publisher=pub)
    assert out == {"batchItemFailures": []}
    assert pub.sent == []


def test_malformed_episode_is_skipped_and_counted_not_failed():
    pub = FakePublisher()
    before = fwd.counters["skipped_malformed"]
    records = [_rec("1", alert_code=None), _rec("2", opened="abc"), _rec("3", vehicle_id=""),
               {"eventName": "INSERT", "dynamodb": {"SequenceNumber": "4"}}, _rec("5")]
    out = fwd.handler({"Records": records}, None, publisher=pub)
    assert out == {"batchItemFailures": []}
    assert [k for k, _ in pub.sent] == ["VIN-T-0001"]
    assert fwd.counters["skipped_malformed"] - before == 4


def test_failed_publish_is_reported_in_batch_item_failures():
    pub = FakePublisher(fail_keys={"VIN-T-0002"})
    records = [_rec("10"), _rec("11", vehicle_id="VIN-T-0002"), _rec("12", status="CLOSED"),
               _rec("13", vehicle_id="VIN-T-0003")]
    out = fwd.handler({"Records": records}, None, publisher=pub)
    # 11 failed; 13 comes after it and is retried with it so per-vehicle order holds; 12 is filtered.
    assert out == {"batchItemFailures": [{"itemIdentifier": "11"}, {"itemIdentifier": "13"}]}
    assert [k for k, _ in pub.sent] == ["VIN-T-0001"]


def test_wire_bytes_through_msk_publisher_key_is_vehicle_id():
    made = []

    class _Future:
        def get(self, timeout=None):
            return object()

    class _Producer:
        def __init__(self, **config):
            self.config, self.sent = config, []
            made.append(self)

        def send(self, topic, key=None, value=None):
            self.sent.append((topic, key, value))
            return _Future()

        def flush(self, timeout=None):
            pass

    pub = MskPublisher("cms-test-ota-critical-events", "b-1:9098", "us-west-2", producer_factory=_Producer)
    out = fwd.handler({"Records": [_rec("1")]}, None, publisher=pub)
    assert out == {"batchItemFailures": []}
    ((topic, key, value),) = made[0].sent
    assert topic == "cms-test-ota-critical-events"
    assert key == b"VIN-T-0001"
    assert json.loads(value) == {"vehicleId": "VIN-T-0001", "alertCode": "BRAKE_FAIL",
                                 "openedAtCarMs": 1700000000000, "episodeKey": "EP#BRAKE_FAIL#1700000000000"}


def test_payload_carries_the_rows_episode_key():
    """Review G5 ota-api: ``episodeKey`` (the row's SK) is forwarded so the status app counts an episode once."""
    pub = FakePublisher()
    key = "EP#BRAKE_FAIL#1700000000123"
    fwd.handler({"Records": [_rec("1", episode_key=key), _rec("2", event="MODIFY", episode_key=key)]}, None,
                publisher=pub)
    assert [p.get("episodeKey") for _, p in pub.sent] == [key, key]
