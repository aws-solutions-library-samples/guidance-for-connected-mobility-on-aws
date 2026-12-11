# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""moto tables on the production key schemas for the scripts' alert-completion tests.

spec: .kiro/specs/2026-11-12-alert-completion-followons/

- dtc-history: (vehicleId HASH S, timestamp RANGE N).
- maintenance-alerts: alertId HASH S; GSI ``vehicleId-timestamp-index``
  (vehicleId HASH S, timestamp RANGE N, projection ALL), the index
  ``dtc_clear.open_code_alerts`` reads.

Call these inside an active ``moto.mock_aws()``.
"""
from __future__ import annotations

DTC_TABLE = "cms-test-storage-dtc-history"
ALERTS_TABLE = "cms-test-storage-maintenance-alerts"


def create_dtc_table(ddb, name: str = DTC_TABLE):
    table = ddb.create_table(
        TableName=name,
        KeySchema=[
            {"AttributeName": "vehicleId", "KeyType": "HASH"},
            {"AttributeName": "timestamp", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "timestamp", "AttributeType": "N"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    table.meta.client.get_waiter("table_exists").wait(TableName=name)
    return table


def create_alerts_table(ddb, name: str = ALERTS_TABLE):
    table = ddb.create_table(
        TableName=name,
        KeySchema=[{"AttributeName": "alertId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "alertId", "AttributeType": "S"},
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "timestamp", "AttributeType": "N"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": "vehicleId-timestamp-index",
            "KeySchema": [
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "timestamp", "KeyType": "RANGE"},
            ],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )
    table.meta.client.get_waiter("table_exists").wait(TableName=name)
    return table


def put_alert(table, vehicle_id: str, ts: int, code, status: str = "OPEN", severity: str = "LOW") -> str:
    """Write one alert the way the UDS path keys it: ``vehicleId|<row ts>|code|severity``."""
    alert_id = f"{vehicle_id}|{ts}|{code}|{severity}"
    item = {
        "alertId": alert_id,
        "vehicleId": vehicle_id,
        "timestamp": ts,
        "status": status,
        "severity": severity,
    }
    if code is not None:
        item["dtcCode"] = code
    table.put_item(Item=item)
    return alert_id


def alert_status(table, alert_id: str):
    item = table.get_item(Key={"alertId": alert_id}, ConsistentRead=True).get("Item") or {}
    return item.get("status")


def alert_item(table, alert_id: str) -> dict:
    return table.get_item(Key={"alertId": alert_id}, ConsistentRead=True).get("Item") or {}
