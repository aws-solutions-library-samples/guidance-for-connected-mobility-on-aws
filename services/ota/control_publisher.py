# SPDX-License-Identifier: Apache-2.0
"""MSK producer for OTA records (``ota-control`` from the OTA API, ``ota-critical-events`` from the forwarder).

IAM SASL (OAUTHBEARER with an MSK IAM token) as in ``services/connectors/oem1/kafka_producer.py``. Every
``publish`` sends with ``acks="all"``, flushes and waits for the broker ack, and raises on any failure: the OTA
API's transitions rely on publish raising, never on a silent drop.
"""
from __future__ import annotations

import json
from typing import Any, Callable

SEND_TIMEOUT_S = 30


def _json_default(o: Any) -> Any:
    # DynamoDB items carry Decimal numbers; integers stay integers.
    from decimal import Decimal  # noqa: PLC0415
    if isinstance(o, Decimal):
        return int(o) if o == o.to_integral_value() else float(o)
    raise TypeError(f"not JSON serializable: {type(o).__name__}")


def encode_value(record: dict) -> bytes:
    """The Kafka value for ``record``: compact JSON, UTF-8."""
    return json.dumps(record, separators=(",", ":"), sort_keys=True, default=_json_default).encode("utf-8")


class _IAMTokenProvider:
    """Duck-typed ``sasl_oauth_token_provider``: kafka-python-ng calls ``.token()``."""

    def __init__(self, region: str) -> None:
        self._region = region

    def token(self) -> str:
        from aws_msk_iam_sasl_signer import MSKAuthTokenProvider  # noqa: PLC0415  (lazy)
        tok, _ = MSKAuthTokenProvider.generate_auth_token(self._region)
        return tok


def producer_config(bootstrap: str, region: str) -> dict:
    """``KafkaProducer`` keyword arguments: MSK IAM SASL, ``acks="all"``."""
    return {
        "bootstrap_servers": bootstrap.split(","),
        "security_protocol": "SASL_SSL",
        "sasl_mechanism": "OAUTHBEARER",
        "sasl_oauth_token_provider": _IAMTokenProvider(region),
        "acks": "all",
        "retries": 5,
    }


def _default_factory(**config: Any) -> Any:
    from kafka import KafkaProducer  # noqa: PLC0415  (lazy: tests inject a fake factory)
    return KafkaProducer(**config)


class MskPublisher:
    """``ControlPublisher`` (``services/ota/deps.py``) over one MSK topic.

    ``producer_factory(**producer_config(...))`` returns an object with the ``KafkaProducer``
    ``send``/``flush`` API; it is called on the first publish, never at construction.
    """

    def __init__(self, topic: str, bootstrap: str, region: str,
                 producer_factory: Callable[..., Any] | None = None) -> None:
        if not topic or not bootstrap or not region:
            raise ValueError("MskPublisher needs topic, bootstrap and region")
        self.topic = topic
        self._bootstrap = bootstrap
        self._region = region
        self._factory = producer_factory or _default_factory
        self._producer: Any = None

    def _get_producer(self) -> Any:
        if self._producer is None:
            self._producer = self._factory(**producer_config(self._bootstrap, self._region))
        return self._producer

    def publish(self, record: dict) -> None:
        """Send ``record`` keyed by ``record["key"]``; refuses a record without a key."""
        key = record.get("key") if isinstance(record, dict) else None
        self.send(key, record)

    def send(self, key: Any, payload: dict) -> None:
        """Send ``payload`` as JSON under Kafka ``key``; flush, then raise if the broker did not ack."""
        if not isinstance(key, str) or not key:
            raise ValueError("publish refused: record has no Kafka key")
        value = encode_value(payload)
        producer = self._get_producer()
        future = producer.send(self.topic, key=key.encode("utf-8"), value=value)
        producer.flush(timeout=SEND_TIMEOUT_S)
        future.get(timeout=SEND_TIMEOUT_S)  # raises KafkaError if the send failed
