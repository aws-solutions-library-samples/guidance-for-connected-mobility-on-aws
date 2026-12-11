# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The EMF record a failed alert completion prints (spec 2026-11-12-alert-completion-followons).

Run from this directory: python3 -m pytest test_dtc_clear_alert_metric.py -q
"""
import json
import time
from unittest import mock

import dtc_clear


def _lines(capsys):
    return [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]


def test_one_json_line_with_the_metric_the_alarm_reads(capsys):
    before = int(time.time() * 1000)
    dtc_clear.emit_alert_completion_failed('staging', 2, 'main_api')
    lines = _lines(capsys)
    assert len(lines) == 1
    rec = json.loads(lines[0])
    directive = rec['_aws']['CloudWatchMetrics']
    assert directive == [{
        'Namespace': 'CMS/DtcClear',
        'Dimensions': [['Stage']],
        'Metrics': [{'Name': 'AlertCompletionFailed', 'Unit': 'Count'}],
    }]
    assert rec['Stage'] == 'staging'
    assert rec['writer'] == 'main_api'
    assert rec['AlertCompletionFailed'] == 2
    assert isinstance(rec['_aws']['Timestamp'], int)
    assert before <= rec['_aws']['Timestamp'] <= int(time.time() * 1000)


def test_the_constants_are_the_names_in_the_record(capsys):
    assert dtc_clear.ALERT_COMPLETION_METRIC_NAMESPACE == 'CMS/DtcClear'
    assert dtc_clear.ALERT_COMPLETION_METRIC_NAME == 'AlertCompletionFailed'


def test_nothing_is_printed_without_errors(capsys):
    for n in (0, -1):
        dtc_clear.emit_alert_completion_failed('staging', n, 'main_api')
    assert _lines(capsys) == []


def test_a_bad_count_or_a_failing_print_never_raises(capsys):
    dtc_clear.emit_alert_completion_failed('staging', 'x', 'main_api')
    with mock.patch.object(dtc_clear.json, 'dumps', side_effect=TypeError('x')):
        dtc_clear.emit_alert_completion_failed('staging', 1, 'main_api')
    assert _lines(capsys) == []
