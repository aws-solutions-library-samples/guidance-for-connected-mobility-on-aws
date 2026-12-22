# SPDX-License-Identifier: Apache-2.0
"""MskPublisher: key, JSON value, acks=all, flush, and publish raises on a failed send (never drops)."""
from __future__ import annotations

import json

import pytest

from services.ota.control_publisher import MskPublisher


class FakeFuture:
    def __init__(self, producer, error=None):
        self._producer = producer
        self._error = error

    def get(self, timeout=None):
        self._producer.flushed_before_get = self._producer.flushes > 0
        if self._error is not None:
            raise self._error
        return object()


class FakeProducer:
    def __init__(self, config, error=None):
        self.config = config
        self.sent = []
        self.flushes = 0
        self.flushed_before_get = None
        self._error = error

    def send(self, topic, key=None, value=None):
        self.sent.append((topic, key, value))
        return FakeFuture(self, self._error)

    def flush(self, timeout=None):
        self.flushes += 1


def _publisher(error=None):
    made = []

    def factory(**config):
        made.append(FakeProducer(config, error))
        return made[-1]

    return MskPublisher("cms-test-ota-control", "b-1:9098,b-2:9098", "us-west-2", producer_factory=factory), made


def test_publish_sends_key_json_value_with_acks_all_and_flushes():
    pub, made = _publisher()
    assert made == []  # lazy: no producer at construction
    record = {"type": "WaveHalted", "key": "c1#2#HALT", "campaignId": "c1", "wave": 2}
    pub.publish(record)
    (producer,) = made
    assert producer.config["acks"] == "all"
    assert producer.config["security_protocol"] == "SASL_SSL"
    assert producer.config["sasl_mechanism"] == "OAUTHBEARER"
    assert producer.config["bootstrap_servers"] == ["b-1:9098", "b-2:9098"]
    ((topic, key, value),) = producer.sent
    assert topic == "cms-test-ota-control"
    assert key == b"c1#2#HALT"
    assert json.loads(value) == record
    assert producer.flushes == 1
    assert producer.flushed_before_get is True


def test_producer_is_reused_across_publishes():
    pub, made = _publisher()
    pub.publish({"key": "a"})
    pub.publish({"key": "b"})
    assert len(made) == 1 and [k for _, k, _ in made[0].sent] == [b"a", b"b"]


def test_send_failure_raises():
    pub, _ = _publisher(error=RuntimeError("KafkaTimeoutError"))
    with pytest.raises(RuntimeError, match="KafkaTimeoutError"):
        pub.publish({"key": "c1#CANCEL", "type": "CampaignCancelled"})


@pytest.mark.parametrize("record", [{"type": "WaveOpened"}, {"key": ""}, {"key": None}, {"key": 7}])
def test_missing_key_refused_before_any_send(record):
    pub, made = _publisher()
    with pytest.raises(ValueError, match="no Kafka key"):
        pub.publish(record)
    assert made == [] or made[0].sent == []
