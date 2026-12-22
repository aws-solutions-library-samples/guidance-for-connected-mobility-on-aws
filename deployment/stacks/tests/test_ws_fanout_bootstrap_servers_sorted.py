# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""ws_fanout_stack's BOOTSTRAP_SERVERS is the sorted broker list, whatever order MSK or the env override gives.

``get_bootstrap_brokers`` returns brokers in no fixed order; an unsorted copy changes the Lambda env (and updates
the function) on deploys that changed nothing. Same sort as flink_stack.py.
"""
from __future__ import annotations

import os
import sys
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from stacks.ws_fanout_stack import _resolve_bootstrap_servers  # noqa: E402


def _fake_client(name, region_name=None):
    c = mock.MagicMock()
    if name == "cloudformation":
        c.describe_stacks.return_value = {
            "Stacks": [{"Outputs": [{"OutputKey": "MSKClusterArn", "OutputValue": "arn:aws:kafka:x"}]}]
        }
    elif name == "kafka":
        c.get_bootstrap_brokers.return_value = {"BootstrapBrokerStringSaslIam": "b-2:9098,b-1:9098"}
    else:
        raise AssertionError(name)
    return c


def test_msk_lookup_brokers_are_sorted(monkeypatch):
    monkeypatch.delenv("BOOTSTRAP_SERVERS", raising=False)
    with mock.patch("boto3.client", side_effect=_fake_client):
        assert _resolve_bootstrap_servers("test", "us-west-2") == "b-1:9098,b-2:9098"


def test_env_override_brokers_are_sorted(monkeypatch):
    monkeypatch.setenv("BOOTSTRAP_SERVERS", "b-3,b-1")
    with mock.patch("boto3.client", side_effect=AssertionError("no lookup when overridden")):
        assert _resolve_bootstrap_servers("test", "us-west-2") == "b-1,b-3"
