# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for `admin_list_subscriptions/handler.py`.

Issue `issues/2026-10-02-cs-operator-screens-call-subscriber-only-routes/`.

Properties under test:
  * only `connected-services` is admitted; `subscriber` and `platform-admin`
    are refused                                      -> TestAuthorization
  * every page is read, and a cap is reported        -> TestPagination
    (exercised through a botocore Stubber, so the request shape is checked
    against the real DynamoDB model, not a MagicMock that accepts anything)
  * `delivery_target` and `quota` never leave        -> TestProjection
"""
import json
import os
import sys

import boto3
import pytest
from botocore.stub import Stubber

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("DEPLOYMENT_STAGE", "staging")

_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

from admin_list_subscriptions import handler as h  # noqa: E402

_TABLE = "cms-staging-storage-subscriptions-us-west-2-123456789012"


def _event(*, groups=("connected-services",), sub="operator-alice"):
    return {
        "requestContext": {
            "authorizer": {
                "claims": {
                    "sub": sub,
                    "cognito:groups": ",".join(groups) if groups else "",
                    "aud": "cs-portal-test-client",
                    "token_use": "id",
                }
            }
        }
    }


def _ddb_item(sub_id, consumer, *, created="2026-09-20T00:00:00+00:00", vins=("MRDN0000000000001",)):
    """A stored subscription row in DynamoDB wire format."""
    return {
        "subscription_id": {"S": sub_id},
        "consumer_id": {"S": consumer},
        "product_id": {"S": "telemetry-hifi-v1"},
        "vehicle_scope": {"SS": list(vins)},
        "state": {"S": "active"},
        "created_at": {"S": created},
        "updated_at": {"S": created},
        "delivery_target": {"M": {"type": {"S": "https"}, "url": {"S": "https://consumer.example/ingest"}}},
        "quota": {"M": {"limit": {"N": "100"}, "requests_in_window": {"N": "3"}}},
    }


class _Resource:
    """Hands the handler a real boto3 Table whose client is stubbed."""

    def __init__(self, table):
        self._table = table

    def Table(self, name):  # noqa: N802 - boto3 API name
        assert name == _TABLE
        return self._table


@pytest.fixture
def stubbed(monkeypatch):
    monkeypatch.setenv("SUBSCRIPTION_PLANE_TABLE_NAME", _TABLE)
    table = boto3.resource("dynamodb", region_name="us-east-1").Table(_TABLE)
    stubber = Stubber(table.meta.client)
    monkeypatch.setattr(h, "_get_ddb_resource", lambda: _Resource(table))
    with stubber:
        yield stubber
    stubber.assert_no_pending_responses()


def _body(resp):
    return json.loads(resp["body"])


#: The projection, written longhand: exactly the roster fields plus vehicle_scope.
_PROJECTED_LONGHAND = {
    "subscription_id", "consumer_id", "product_id", "state",
    "created_at", "updated_at", "vehicle_scope",
}


def _scan_params(**extra):
    """The exact Scan request the handler must send (Stubber matches it exactly)."""
    return {
        "TableName": _TABLE,
        "ProjectionExpression": h._PROJECTION_EXPRESSION,
        "ExpressionAttributeNames": h._PROJECTION_NAMES,
        **extra,
    }


class TestScanProjection:
    def test_projection_reads_exactly_the_roster_fields(self):
        assert set(h._PROJECTION_NAMES.values()) == _PROJECTED_LONGHAND

    def test_every_placeholder_in_the_expression_is_defined(self):
        used = {p.strip() for p in h._PROJECTION_EXPRESSION.split(",")}
        assert used == set(h._PROJECTION_NAMES)


class TestAuthorization:
    def test_operator_admitted(self, stubbed):
        stubbed.add_response("scan", {"Items": []}, _scan_params())
        resp = h.list_all_handler(_event(), None)
        assert resp["statusCode"] == 200
        assert _body(resp) == {"subscriptions": [], "count": 0, "truncated": False}

    @pytest.mark.parametrize(
        "groups",
        [
            (),
            # A subscriber must never list other subscribers' rows.
            ("subscriber",),
            # Spec D6: platform-admin is not a bypass.
            ("platform-admin",),
            ("subscriber", "platform-admin"),
            ("driver-self",),
            # Exact match only.
            ("connected-services-readonly",),
            ("Connected-Services",),
        ],
    )
    def test_non_operator_denied_without_reading(self, stubbed, groups):
        """A refused caller gets 403 and no Scan is issued.

        The Stubber has no queued response, so any table read raises and the
        handler would return 500, not 403.
        """
        resp = h.list_all_handler(_event(groups=groups), None)
        assert resp["statusCode"] == 403
        assert _body(resp) == {"error": "Forbidden"}

    def test_denial_is_audited_with_actor_and_groups(self, stubbed, caplog):
        caplog.set_level("INFO", logger=h.logger.name)
        h.list_all_handler(_event(groups=("subscriber",), sub="subscriber-mallory"), None)
        denied = [r for r in caplog.records if getattr(r, "outcome", None) == "denied"]
        assert len(denied) == 1
        assert denied[0].actor == "subscriber-mallory"
        assert denied[0].groups == ["subscriber"]

    def test_operator_without_sub_denied(self, stubbed):
        resp = h.list_all_handler(_event(sub=""), None)
        assert resp["statusCode"] == 403

    def test_groups_claim_as_bracketed_string(self, stubbed):
        stubbed.add_response("scan", {"Items": []}, _scan_params())
        event = _event()
        event["requestContext"]["authorizer"]["claims"]["cognito:groups"] = "[connected-services]"
        assert h.list_all_handler(event, None)["statusCode"] == 200

    def test_cors_header_on_success_and_denial(self, stubbed, monkeypatch):
        _ORIGIN = "https://portal.example.com"
        monkeypatch.setenv("CORS_ALLOWED_ORIGIN", _ORIGIN)
        stubbed.add_response("scan", {"Items": []}, _scan_params())
        for resp in (
            h.list_all_handler(_event(), None),
            h.list_all_handler(_event(groups=("subscriber",)), None),
        ):
            assert resp["headers"]["Access-Control-Allow-Origin"] == _ORIGIN

    def test_cors_header_absent_when_origin_unset(self, stubbed, monkeypatch):
        monkeypatch.delenv("CORS_ALLOWED_ORIGIN", raising=False)
        stubbed.add_response("scan", {"Items": []}, _scan_params())
        resp = h.list_all_handler(_event(), None)
        assert "Access-Control-Allow-Origin" not in resp["headers"]


class TestPagination:
    def test_follows_last_evaluated_key_to_exhaustion(self, stubbed):
        page_key = {"subscription_id": {"S": "SUB-A"}}
        stubbed.add_response(
            "scan",
            {"Items": [_ddb_item("SUB-A", "consumer-1")], "LastEvaluatedKey": page_key},
            _scan_params(),
        )
        stubbed.add_response(
            "scan",
            {"Items": [_ddb_item("SUB-B", "consumer-2")]},
            _scan_params(ExclusiveStartKey={"subscription_id": "SUB-A"}),
        )
        body = _body(h.list_all_handler(_event(), None))
        assert {s["subscription_id"] for s in body["subscriptions"]} == {"SUB-A", "SUB-B"}
        assert body["count"] == 2
        assert body["truncated"] is False

    def test_cap_reports_truncated(self, stubbed, monkeypatch):
        monkeypatch.setattr(h, "_MAX_ITEMS", 2)
        stubbed.add_response(
            "scan",
            {
                "Items": [_ddb_item("SUB-A", "c1"), _ddb_item("SUB-B", "c2")],
                "LastEvaluatedKey": {"subscription_id": {"S": "SUB-B"}},
            },
            _scan_params(),
        )
        body = _body(h.list_all_handler(_event(), None))
        assert body["count"] == 2
        assert body["truncated"] is True

    def test_one_page_over_the_cap_reports_truncated(self, stubbed, monkeypatch):
        """A single page larger than the cap, with no LastEvaluatedKey.

        What a growing table hits first: one 1 MB Scan page can hold more rows
        than the cap and still be the last page, so `len(items) > cap` is the
        only signal that rows were dropped.
        """
        monkeypatch.setattr(h, "_MAX_ITEMS", 2)
        stubbed.add_response(
            "scan",
            {"Items": [_ddb_item("SUB-A", "c1"), _ddb_item("SUB-B", "c2"), _ddb_item("SUB-C", "c3")]},
            _scan_params(),
        )
        body = _body(h.list_all_handler(_event(), None))
        assert body["count"] == 2
        assert body["truncated"] is True

    def test_exactly_cap_with_no_more_pages_is_not_truncated(self, stubbed, monkeypatch):
        monkeypatch.setattr(h, "_MAX_ITEMS", 2)
        stubbed.add_response(
            "scan",
            {"Items": [_ddb_item("SUB-A", "c1"), _ddb_item("SUB-B", "c2")]},
            _scan_params(),
        )
        assert _body(h.list_all_handler(_event(), None))["truncated"] is False

    def test_newest_first(self, stubbed):
        stubbed.add_response(
            "scan",
            {
                "Items": [
                    _ddb_item("SUB-OLD", "c1", created="2026-09-01T00:00:00+00:00"),
                    _ddb_item("SUB-NEW", "c2", created="2026-09-30T00:00:00+00:00"),
                ]
            },
            _scan_params(),
        )
        body = _body(h.list_all_handler(_event(), None))
        assert [s["subscription_id"] for s in body["subscriptions"]] == ["SUB-NEW", "SUB-OLD"]

    def test_unset_table_name_is_500_not_a_guess(self, monkeypatch):
        monkeypatch.delenv("SUBSCRIPTION_PLANE_TABLE_NAME", raising=False)
        assert h.list_all_handler(_event(), None)["statusCode"] == 500


class TestProjection:
    def test_returns_exactly_the_roster_fields(self, stubbed):
        stubbed.add_response(
            "scan",
            {"Items": [_ddb_item("SUB-A", "consumer-1", vins=("VIN2", "VIN1"))]},
            _scan_params(),
        )
        sub = _body(h.list_all_handler(_event(), None))["subscriptions"][0]
        assert set(sub) == {
            "subscription_id",
            "consumer_id",
            "product_id",
            "vehicle_scope",
            "vehicle_scope_count",
            "state",
            "created_at",
            "updated_at",
        }
        assert sub["consumer_id"] == "consumer-1"
        assert sub["vehicle_scope"] == ["VIN1", "VIN2"]
        assert sub["vehicle_scope_count"] == 2

    def test_delivery_target_and_quota_never_in_body(self, stubbed):
        stubbed.add_response(
            "scan", {"Items": [_ddb_item("SUB-A", "consumer-1")]}, _scan_params()
        )
        raw = h.list_all_handler(_event(), None)["body"]
        assert "delivery_target" not in raw
        assert "consumer.example" not in raw
        assert "quota" not in raw
        assert "requests_in_window" not in raw
