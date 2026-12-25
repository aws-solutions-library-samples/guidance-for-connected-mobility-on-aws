# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Paging through IoT list APIs must end, or fail closed, on every response shape.

Issue ``issues/2026-10-02-iot-create-path-list-things-loop-never-ends-on-mock/``:
the vehicleId uniqueness loops stopped only when ``resp.get("nextToken")`` was
falsy, so a ``MagicMock`` client (truthy token) looped forever, and a service
that kept returning a token would have held ``POST /vehicles`` until the Lambda
timed out.

Every fake here raises ``AssertionError`` once it is called more often than the
correct code needs, so a mutation that removes a guard makes the test FAIL
instead of hanging. The index-level test also runs under ``SIGALRM``.
"""
from __future__ import annotations

import os
import signal
import sys
from unittest.mock import MagicMock

import pytest

_HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _HANDLER_DIR)

os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("REDIS_ENDPOINT", "")
os.environ.setdefault("VEHICLES_TABLE_NAME", "test-vehicles")
os.environ.setdefault("FLEETS_TABLE_NAME", "test-fleets")
os.environ.setdefault("DASHBOARD_METRICS_CACHE_TABLE", "test-cache")
os.environ.setdefault("MODEL_MANIFEST_TABLE_NAME", "test-model-manifest")
os.environ.setdefault("VEHICLE_CERTIFICATES_TABLE_NAME", "test-vehicle-certificates")
os.environ.setdefault("CAMPAIGNS_TABLE_NAME", "test-campaigns")

import iot_device_policy as idp  # noqa: E402


class _Pages:
    """Callable fake for a paginated list API.

    ``responses`` is consumed in order; ``forever`` (a callable taking the call
    number) supplies responses after that. More than ``limit`` calls raises
    ``AssertionError`` so an unbounded loop shows up as a failure.
    """

    def __init__(self, responses=(), forever=None, limit=50):
        self.responses = list(responses)
        self.forever = forever
        self.limit = limit
        self.calls: list[dict] = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) > self.limit:
            raise AssertionError(f"called {len(self.calls)} times: the loop is not bounded")
        n = len(self.calls)
        if n <= len(self.responses):
            return self.responses[n - 1]
        if self.forever is None:
            raise AssertionError(f"unexpected call {n}: {kwargs}")
        return self.forever(n)


def _limited_mock_client(limit=5):
    """MagicMock IoT client whose list_things raises after ``limit`` calls.

    Correct code fails closed on the first (MagicMock) response; an unbounded
    loop reaches the limit and gets an AssertionError, which no test expects.
    """
    client = MagicMock()
    count = {"n": 0}

    def _list_things(**_kwargs):
        count["n"] += 1
        if count["n"] > limit:
            raise AssertionError(f"list_things called {count['n']} times: the loop is not bounded")
        return MagicMock()

    client.list_things.side_effect = _list_things
    return client


# ── collect_pages ──────────────────────────────────────────────────────────


def test_follows_next_token_to_the_last_page():
    call = _Pages([
        {"things": [{"thingName": "A"}], "nextToken": "t1"},
        {"things": [{"thingName": "B"}]},
    ])
    out = idp.collect_pages(call, "things", attributeName="vehicleId", attributeValue="V")
    assert [t["thingName"] for t in out] == ["A", "B"]
    assert call.calls == [
        {"attributeName": "vehicleId", "attributeValue": "V"},
        {"attributeName": "vehicleId", "attributeValue": "V", "nextToken": "t1"},
    ]


def test_empty_string_token_ends_paging():
    call = _Pages([{"things": [], "nextToken": ""}])
    assert idp.collect_pages(call, "things") == []
    assert len(call.calls) == 1


def test_missing_result_key_is_an_empty_page():
    call = _Pages([{}])
    assert idp.collect_pages(call, "things") == []


def test_mock_response_fails_closed_on_the_first_call():
    """The reported hang: a MagicMock response has a truthy, non-string nextToken."""
    client = MagicMock()
    with pytest.raises(RuntimeError):
        idp.collect_pages(client.list_things, "things", attributeName="vehicleId")
    assert client.list_things.call_count == 1


def test_non_string_token_fails_closed():
    call = _Pages([{"things": [], "nextToken": 7}])
    with pytest.raises(RuntimeError, match="nextToken"):
        idp.collect_pages(call, "things")
    assert len(call.calls) == 1


def test_non_list_result_fails_closed():
    call = _Pages([{"things": {"thingName": "A"}}])
    with pytest.raises(RuntimeError, match="things"):
        idp.collect_pages(call, "things")


def test_repeated_token_fails_closed_after_two_calls():
    call = _Pages(forever=lambda n: {"things": [], "nextToken": "same"})
    with pytest.raises(RuntimeError, match="repeat"):
        idp.collect_pages(call, "things")
    assert len(call.calls) == 2


def test_page_cap_fails_closed():
    call = _Pages(forever=lambda n: {"things": [], "nextToken": f"t{n}"}, limit=8)
    with pytest.raises(RuntimeError, match="pages"):
        idp.collect_pages(call, "things", max_pages=5)
    assert len(call.calls) == 5


def test_max_pages_is_not_sent_to_the_api():
    call = _Pages([{"things": []}])
    idp.collect_pages(call, "things", max_pages=3, attributeName="x")
    assert call.calls == [{"attributeName": "x"}]


# ── vehicleId lookups ──────────────────────────────────────────────────────


def test_vehicle_id_lookup_sends_exact_match_kwargs_and_is_capped():
    calls = []

    class Client:
        def list_things(self, **kwargs):
            calls.append(kwargs)
            if len(calls) > idp.VEHICLE_ID_LOOKUP_MAX_PAGES + 5:
                raise AssertionError("not bounded")
            return {"things": [], "nextToken": f"t{len(calls)}"}

    with pytest.raises(RuntimeError, match="pages"):
        idp.list_things_with_vehicle_id(Client(), "VEH-1")
    assert len(calls) == idp.VEHICLE_ID_LOOKUP_MAX_PAGES
    assert calls[0] == {"attributeName": "vehicleId", "attributeValue": "VEH-1"}
    assert "usePrefixAttributeValue" not in calls[0]


def test_check_vehicleid_unique_fails_closed_on_mock_client():
    client = _limited_mock_client()
    with pytest.raises(RuntimeError):
        idp.check_vehicleid_unique(client, "VEH-1", "VIN0001")
    assert client.list_things.call_count == 1


def test_post_mint_provision_fails_closed_before_attaching_on_mock_client():
    client = _limited_mock_client()
    with pytest.raises(RuntimeError):
        idp.post_mint_provision(client, "staging", "VIN0001", "VEH-1", "arn:aws:iot:r:a:cert/x",
                                thing_type_name="MERIDIAN-AZIMUTH", sim_clients=True)
    client.attach_thing_principal.assert_not_called()
    client.attach_principal_policy.assert_not_called()


# ── index.py create path ───────────────────────────────────────────────────


class _Timeout(BaseException):
    """BaseException so the helper's broad ``except Exception`` cannot swallow it."""


def _alarm(_signum, _frame):
    raise _Timeout("_issue_vehicle_certificate did not return within 5 s")


def test_create_path_returns_and_mints_nothing_with_a_mock_iot_client():
    """index._issue_vehicle_certificate must return (not hang) and must not mint."""
    import index  # noqa: E402

    iot = _limited_mock_client()
    ddb = MagicMock()
    item = {"vin": "1G1FY6S07N4100001", "vehicleId": "VEH-1", "modelManifestName": "MERIDIAN-AZIMUTH"}
    old = signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(5)
    try:
        index._issue_vehicle_certificate(iot, ddb, item, None)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    assert item["hasCertificate"] is False
    assert "refusing" in item["certificateError"]
    # Structural, not just the message: one lookup, then fail closed.
    assert iot.list_things.call_count == 1
    iot.create_keys_and_certificate.assert_not_called()
    iot.attach_thing_principal.assert_not_called()


def test_create_path_post_write_lookup_is_bounded():
    """Review pager cycle 1 W1: the pre-mint lookup passes (no matches, no token);
    the post-write lookup then keeps returning fresh tokens. The certificate must
    be refused and nothing attached, without looping."""
    import index  # noqa: E402

    iot = MagicMock()
    iot.create_keys_and_certificate.return_value = {
        "certificateArn": "arn:aws:iot:us-east-1:123456789012:cert/abc",
        "certificateId": "abc",
        "certificatePem": "PEM",
        "keyPair": {"PublicKey": "PUB", "PrivateKey": "PRIV"},
    }
    calls = []

    def _list_things(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {"things": []}
        if len(calls) > idp.VEHICLE_ID_LOOKUP_MAX_PAGES + 5:
            raise AssertionError("post-write lookup is not bounded")
        return {"things": [], "nextToken": f"t{len(calls)}"}

    iot.list_things.side_effect = _list_things
    iot.describe_thing_type.return_value = {  # SDV OTA D4: a usable model thing type
        "thingTypeProperties": {"searchableAttributes": ["vehicleId"]},
        "thingTypeMetadata": {"deprecated": False},
    }
    item = {"vin": "1G1FY6S07N4100001", "vehicleId": "VEH-1", "modelManifestName": "MERIDIAN-AZIMUTH"}
    old = signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(5)
    try:
        index._issue_vehicle_certificate(iot, MagicMock(), item, None)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    assert item["hasCertificate"] is False
    assert "refusing" in item["certificateError"]
    assert len(calls) == 1 + idp.VEHICLE_ID_LOOKUP_MAX_PAGES
    iot.create_keys_and_certificate.assert_called_once()
    iot.attach_thing_principal.assert_not_called()
    iot.attach_principal_policy.assert_not_called()
