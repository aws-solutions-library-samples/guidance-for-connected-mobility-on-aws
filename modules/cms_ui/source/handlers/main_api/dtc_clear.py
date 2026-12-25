# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A DTC clear marks every active dtc-history row of the code, not one row.

issues/2026-10-05-remote-clear-misses-legacy-active-rows (option 1, PO-recommended,
user-approved 2026-10-05).

Several rows can exist for one (vehicleId, code): different producers, legacy rows
written before `activeCode`, rows a replay re-created. The readers (CMS vehicle health,
AVX's four readers) skip cleared rows and then take the newest remaining row per code,
so when "Mark cleared" marked only the row it was given, an older active row of the same
code became the one they showed and the fault looked uncleared.

"Active" here is the readers' own rule (`vehicle_health._row_is_cleared`, negated), so
after a clear no reader can find an active row of the code. Rows already cleared keep
their record: a remote clear's `CLEARED_REMOTE`, `clearedBy` and attestation are not
overwritten by a later "Mark cleared".

Each write is conditioned on the row's `status` still being what was read, so a clear
racing another clear (or a producer re-raising the row) never overwrites the other's
record; a lost race is skipped, not an error.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime

import vehicle_health

logger = logging.getLogger(__name__)

# ── The code's open maintenance alerts (spec 2026-11-12-dtc-clear-completes-alert) ──
# DMS attaches a car's codes from its alerts that are OPEN, SCHEDULED or IN_PROGRESS
# (DMS owner_appointments._ACTIVE_ALERT_STATUSES), so a clear completes exactly those,
# written the way PATCH /api/v1/maintenance-alerts/{alertId} stores a status (status +
# updatedAt), which DmsAlertPublisher forwards as a status change. The commands response
# handler holds a copy of these five constants; its parity test reads them from here.
OPEN_ALERT_STATUSES = ('OPEN', 'SCHEDULED', 'IN_PROGRESS')
ALERTS_INDEX = 'vehicleId-timestamp-index'
ALERT_COMPLETE_UPDATE = 'SET #s = :s, updatedAt = :u'
ALERT_COMPLETE_CONDITION = '#s = :prev AND vehicleId = :v AND dtcCode = :c'
# The read: the vehicle's partition of the index, alerts raised at or before the clear.
ALERTS_KEY_CONDITION = 'vehicleId = :v AND #ts <= :t'

# ── An alarm on failed completions (spec 2026-11-12-alert-completion-followons) ──
# Each Lambda writer prints one CloudWatch Embedded Metric Format record per call whose
# alert completion had errors, value = the number of DTC_CLEAR_ALERT_COMPLETION_FAILED lines
# it logged. Alarm `cms-{stage}-dtc-clear-alert-completion-failed` (cms-{stage}-commands
# stack) reads these two names; the commands response handler holds copies, pinned by the
# same parity test as the constants above.
ALERT_COMPLETION_METRIC_NAMESPACE = 'CMS/DtcClear'
ALERT_COMPLETION_METRIC_NAME = 'AlertCompletionFailed'


def emit_alert_completion_failed(stage, errors, writer):
    """Print the EMF record for `errors` failed alert completions; nothing when errors <= 0.

    Dimension `Stage` (the alarm filters on it); `writer` ('main_api' or 'remote_clear') is
    a plain property, readable in the log line. Never raises.
    """
    try:
        count = int(errors)
        if count <= 0:
            return
        record = {
            '_aws': {
                'Timestamp': int(time.time() * 1000),
                'CloudWatchMetrics': [{
                    'Namespace': ALERT_COMPLETION_METRIC_NAMESPACE,
                    'Dimensions': [['Stage']],
                    'Metrics': [{'Name': ALERT_COMPLETION_METRIC_NAME, 'Unit': 'Count'}],
                }],
            },
            'Stage': str(stage),
            'writer': str(writer),
            ALERT_COMPLETION_METRIC_NAME: count,
        }
        print(json.dumps(record))
    except Exception:  # noqa: BLE001  (a metric must never change the clear's outcome)
        pass


def open_code_alerts(alerts_table, vehicle_id, code, until_ms):
    """Every OPEN/SCHEDULED/IN_PROGRESS alert of `code` on the vehicle raised at or before
    `until_ms` (the alert's `timestamp`, epoch ms), all pages.

    The bound keeps an alert a recurrence raised after the clear OPEN: its new dtc-history
    row is ACTIVE, and completing its alert would hide an active fault from DMS.
    """
    kwargs = {
        'IndexName': ALERTS_INDEX,
        'KeyConditionExpression': ALERTS_KEY_CONDITION,
        'ExpressionAttributeValues': {':v': vehicle_id, ':t': until_ms},
        'ProjectionExpression': '#s, alertId, vehicleId, dtcCode, #ts',
        'ExpressionAttributeNames': {'#s': 'status', '#ts': 'timestamp'},
    }
    alerts = []
    while True:
        resp = alerts_table.query(**kwargs)
        for item in resp.get('Items', []):
            if (item.get('vehicleId') == vehicle_id
                    and item.get('dtcCode') == code
                    and item.get('status') in OPEN_ALERT_STATUSES):
                alerts.append(item)
        lek = resp.get('LastEvaluatedKey')
        if not lek:
            return alerts
        kwargs['ExclusiveStartKey'] = lek


def complete_code_alerts(alerts_table, vehicle_id, code, now_iso):
    """Set the vehicle's open alerts of `code` raised by `now_iso` to COMPLETED.

    `now_iso` is the clear's instant (`datetime.now(timezone.utc).isoformat()`), stored as
    each alert's `updatedAt`. Each write is conditioned on the status read, the vehicle and
    the code. Returns (completed, errors) and never raises: a failed read counts one error,
    a failed write one error per alert, and a lost race (ConditionalCheckFailedException)
    counts in neither. Every error logs DTC_CLEAR_ALERT_COMPLETION_FAILED.
    """
    completed = 0
    errors = 0
    try:
        until_ms = int(datetime.fromisoformat(now_iso).timestamp() * 1000)
        alerts = open_code_alerts(alerts_table, vehicle_id, code, until_ms)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            'DTC_CLEAR_ALERT_COMPLETION_FAILED vehicle=%s code=%s exc=%s',
            vehicle_id, code, type(exc).__name__,
        )
        return 0, 1
    for alert in alerts:
        alert_id = alert.get('alertId')
        prev_status = alert.get('status')
        try:
            alerts_table.update_item(
                Key={'alertId': alert_id},
                UpdateExpression=ALERT_COMPLETE_UPDATE,
                ConditionExpression=ALERT_COMPLETE_CONDITION,
                ExpressionAttributeNames={'#s': 'status'},
                ExpressionAttributeValues={
                    ':s': 'COMPLETED',
                    ':u': now_iso,
                    ':prev': prev_status,
                    ':v': vehicle_id,
                    ':c': code,
                },
            )
            completed += 1
        except Exception as exc:  # noqa: BLE001
            if _conditional_failed(exc):
                continue  # lost race — skip
            logger.error(
                'DTC_CLEAR_ALERT_COMPLETION_FAILED vehicle=%s code=%s alertId=%s exc=%s',
                vehicle_id, code, alert_id, type(exc).__name__,
            )
            errors += 1
    return completed, errors


def code_rows(dtc_table, vehicle_id, code):
    """Every dtc-history row of `code` on the vehicle, all pages (consistent read).

    The table's key is (vehicleId, timestamp), so this reads the vehicle's partition with
    a filter on `code`; `activeCode` (the sparse index) misses rows written before it.
    """
    kwargs = {
        'KeyConditionExpression': 'vehicleId = :v',
        'FilterExpression': '#c = :c',
        'ExpressionAttributeNames': {'#c': 'code'},
        'ExpressionAttributeValues': {':v': vehicle_id, ':c': code},
        'ConsistentRead': True,
    }
    rows = []
    while True:
        resp = dtc_table.query(**kwargs)
        if not isinstance(resp, dict):
            raise TypeError('dtc-history query returned a non-DynamoDB response')
        rows.extend(resp.get('Items', []))
        lek = resp.get('LastEvaluatedKey')
        if not lek:
            return rows
        if not isinstance(lek, dict):
            raise TypeError('dtc-history query returned a non-DynamoDB LastEvaluatedKey')
        kwargs['ExclusiveStartKey'] = lek


def active(rows):
    """The rows a reader still counts as active."""
    return [r for r in rows if not vehicle_health._row_is_cleared(r)]


def _conditional_failed(exc):
    return (getattr(exc, 'response', None) or {}).get('Error', {}).get('Code') == 'ConditionalCheckFailedException'


def mark_cleared(dtc_table, row, update_expression, values):
    """Apply `update_expression` (it must SET `#s`, the status) to one row if its status
    is unchanged since it was read.

    `values` are the expression's ExpressionAttributeValues. Returns False when the row
    changed since it was read (someone else cleared or re-raised it).
    """
    if '#s = ' not in update_expression or ':prev' in values:
        raise ValueError('update must SET #s (status) and not use :prev')
    values = dict(values)
    if 'status' in row:
        condition = '#s = :prev'
        values[':prev'] = row['status']
    else:
        condition = 'attribute_not_exists(#s)'
    try:
        dtc_table.update_item(
            Key={'vehicleId': row['vehicleId'], 'timestamp': row['timestamp']},
            UpdateExpression=update_expression,
            ConditionExpression=condition,
            ExpressionAttributeNames={'#s': 'status'},
            ExpressionAttributeValues=values,
        )
        return True
    except Exception as exc:  # noqa: BLE001 — only a lost race is swallowed
        if _conditional_failed(exc):
            return False
        raise
