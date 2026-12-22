# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Daily ``sim_device_policy.check(expect_narrow=True)`` for one stage (spec 2026-12-21-v061-s5-s7 T4).

Runs checks (a) and (b) of ``deployment/scripts/sim_device_policy.py`` (``--check --expect-narrow``,
no ``--allow-empty``, no ``--sim-client-log-days``) and publishes ``DevicePolicyCheckFailed`` (1 on a
failed check, 0 on a pass) to ``METRIC_NAMESPACE`` with dimension ``Stage``. If the check itself
errors (an AWS call fails, a page loop overruns), the handler logs it and re-raises, so the Lambda's
``Errors`` metric counts it and no ``DevicePolicyCheckFailed`` datapoint is written; the stack's
alarm covers both, and missing data.

The asset is staged at synth by ``deployment/stacks/device_policy_check_stack.py``: this file plus
copies of ``sim_device_policy.py``, ``readonly_guard.py`` and ``iot_device_policy.py`` side by side
at the asset root (``/var/task``). ``sim_device_policy`` puts its own directory on ``sys.path`` and
imports the other two from there; the handler adds its own directory for the same reason, so the
layout works with or without ``/var/task`` already on the path.

Read-only by construction: before any client exists, ``readonly_guard.install_allowlist_guard``
admits reads plus exactly ``PutMetricData`` (``readonly_guard`` classifies it as a write: it is not
a ``Describe``/``Get``/``List``/... operation). Any other write raises ``ReadOnlyViolation``.

Environment: ``STAGE``, ``CERT_TABLE``, ``METRIC_NAMESPACE``.
"""
from __future__ import annotations

import logging
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import readonly_guard  # noqa: E402
import sim_device_policy  # noqa: E402

METRIC_NAME = "DevicePolicyCheckFailed"
#: The only write this function makes. Everything else must be a read.
ALLOWED_WRITES = frozenset({"PutMetricData"})

logger = logging.getLogger("device_policy_check")
logger.setLevel(logging.INFO)


def _install_guard() -> None:
    readonly_guard.install_allowlist_guard(ALLOWED_WRITES)


def _clients():
    import boto3

    session = boto3.Session()
    return (session.client("iot"), session.client("dynamodb"),
            session.client("secretsmanager"), session.client("cloudwatch"))


def handler(event, context):
    stage = os.environ["STAGE"]
    table = os.environ["CERT_TABLE"]
    namespace = os.environ["METRIC_NAMESPACE"]

    _install_guard()  # before any client is built
    iot, ddb, sm, cw = _clients()

    try:
        rc = sim_device_policy.check(iot, ddb, sm, stage=stage, table=table,
                                     expect_narrow=True, allow_empty=False, out=logger.info)
    except Exception:
        logger.exception("device policy check errored (stage=%s); no metric written", stage)
        raise

    failed = 0 if rc == 0 else 1
    cw.put_metric_data(
        Namespace=namespace,
        MetricData=[{
            "MetricName": METRIC_NAME,
            "Dimensions": [{"Name": "Stage", "Value": stage}],
            "Value": failed,
            "Unit": "Count",
        }],
    )
    logger.info("%s=%d (stage=%s)", METRIC_NAME, failed, stage)
    return {"stage": stage, METRIC_NAME: failed}
