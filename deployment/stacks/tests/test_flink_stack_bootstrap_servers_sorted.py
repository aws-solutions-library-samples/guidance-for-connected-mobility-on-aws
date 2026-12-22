# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every Flink app's ``bootstrap.servers`` is the sorted broker list, whatever order MSK returned.

Issue 2026-12-06-flink-bootstrap-servers-unsorted: ``aws kafka get-bootstrap-brokers`` returns the brokers in no
fixed order; flink_stack.py copied the string as given, so the same cluster could render a different property and
an app update (restart) on a deploy that changed nothing. Same fix as fwe_lake_writer.py (2b,
``test_fwe_lake_writer.py`` M-BS-UNSORTED).

Mutant tried (prompt 34): the sort removed from flink_stack.py → both tests fail.
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from aws_cdk import App, Environment, Stack  # noqa: E402
from aws_cdk import aws_dynamodb as dynamodb  # noqa: E402
from aws_cdk import aws_ec2 as ec2  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks.flink_stack import FlinkStack  # noqa: E402

ENV = Environment(account="123456789012", region="us-west-2")
_B1 = "b-1.cmstestmskcluster.example.c2.kafka.us-west-2.amazonaws.com:9098"
_B2 = "b-2.cmstestmskcluster.example.c2.kafka.us-west-2.amazonaws.com:9098"
_B3 = "b-3.cmstestmskcluster.example.c2.kafka.us-west-2.amazonaws.com:9098"


def _bootstrap_by_app(monkeypatch, brokers: str) -> dict[str, str]:
    monkeypatch.setenv("BOOTSTRAP_SERVERS", brokers)
    app = App()
    net = Stack(app, "cms-test-msk-bss", env=ENV)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    storage = Stack(app, "cms-test-storage-bss", env=ENV)
    pk = dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING)
    tbls = {
        k: dynamodb.Table(storage, k, table_name=f"cms-test-storage-{k}", partition_key=pk)
        for k in ("vehicles", "fleet_enrollment", "maintenance_events",
                  "safety_events", "telemetry", "trips")
    }
    flink = FlinkStack(
        app, "cms-test-flink-bss", storage_tables=tbls,
        msk_stack=SimpleNamespace(vpc=vpc, msk_security_group=sg, redis_endpoint="redis.test:6379"),
        env=ENV,
    )
    out = {}
    for lid, res in Template.from_stack(flink).find_resources("AWS::KinesisAnalyticsV2::Application").items():
        groups = (res["Properties"].get("ApplicationConfiguration", {})
                  .get("EnvironmentProperties", {}).get("PropertyGroups", []))
        for g in groups:
            if "bootstrap.servers" in g.get("PropertyMap", {}):
                out[f"{lid}/{g['PropertyGroupId']}"] = g["PropertyMap"]["bootstrap.servers"]
    return out


@pytest.fixture(scope="module")
def mp():
    m = pytest.MonkeyPatch()
    yield m
    m.undo()


@pytest.fixture(scope="module")
def two_orders(mp):
    return (_bootstrap_by_app(mp, f"{_B2},{_B3},{_B1}"),
            _bootstrap_by_app(mp, f" {_B1}, {_B3},{_B2},"))


def test_both_orders_render_the_same_property(two_orders):
    a, b = two_orders
    assert len(a) >= 5, f"expected the stack's Flink apps, found {sorted(a)}"
    assert a == b


def test_property_is_the_sorted_list(two_orders):
    a, _ = two_orders
    assert set(a.values()) == {f"{_B1},{_B2},{_B3}"}
