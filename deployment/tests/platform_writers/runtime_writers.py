# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Builders for the platform contract test (see __init__): flink, lks, simulation, commands, fleetwise.
Each synthesizes the real stack class alone; cross-stack inputs are fakes (setups copied from the stack tests under
deployment/stacks/tests/). ``msk`` is built in data_writers.py (two builders for one writer are refused)."""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_DEPLOYMENT = Path(__file__).resolve().parents[2]
_ACCOUNT = "123456789012"
_REGION = "us-west-2"


@contextmanager
def _stage_env(stage: str, **extra: str):
    # Stacks read DEPLOYMENT_STAGE at synth and resolve assets relative to deployment/.
    cwd = os.getcwd()
    with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": stage, **extra}):
        os.chdir(_DEPLOYMENT)
        try:
            yield
        finally:
            os.chdir(cwd)


def _env():
    from aws_cdk import Environment

    return Environment(account=_ACCOUNT, region=_REGION)


def _template(stack) -> dict:
    from aws_cdk.assertions import Template

    return Template.from_stack(stack).to_json()


def build_flink(stage: str) -> dict:
    # Setup from test_flink_stack_jar_bucket_no_delete.py.
    from aws_cdk import App, Stack
    from aws_cdk import aws_dynamodb as dynamodb
    from aws_cdk import aws_ec2 as ec2
    from stacks.flink_stack import FlinkStack

    with _stage_env(stage):
        app = App()
        net = Stack(app, f"cms-{stage}-msk", env=_env())
        vpc = ec2.Vpc(net, "Vpc", max_azs=2)
        sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
        storage = Stack(app, f"cms-{stage}-storage", env=_env())
        pk = dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING)
        tables = {
            k: dynamodb.Table(storage, k, table_name=f"cms-{stage}-storage-{k}", partition_key=pk)
            for k in ("vehicles", "fleet_enrollment", "maintenance_events", "safety_events", "telemetry", "trips")
        }
        flink = FlinkStack(app, f"cms-{stage}-flink", storage_tables=tables,
                           msk_stack=SimpleNamespace(vpc=vpc, msk_security_group=sg, redis_endpoint="redis.test:6379"),
                           env=_env())
        return _template(flink)


def build_lks(stage: str) -> dict:
    from aws_cdk import App
    from stacks.lks_stack import LastKnownStateStack

    with _stage_env(stage):
        return _template(LastKnownStateStack(App(), f"cms-{stage}-lks", stage=stage, env=_env()))


def build_simulation(stage: str) -> dict:
    # Setup from test_simulation_stack_live_tier.py.
    from aws_cdk import App
    from stacks.simulation_stack import SimulationStack

    with _stage_env(stage, SIM_IMAGE_MODE_CMS_SIM_SERVICE="asset", SIM_IMAGE_ALLOW_STALE="1",
                    DEPLOY_SIMULATION="true"):
        return _template(SimulationStack(App(), f"cms-{stage}-simulation", env=_env()))


def build_commands(stage: str) -> dict:
    from aws_cdk import App
    from stacks.commands_stack import CommandsStack

    with _stage_env(stage):
        return _template(CommandsStack(App(), f"cms-{stage}-commands", env=_env()))


def build_fleetwise(stage: str) -> dict:
    from aws_cdk import App
    from stacks.fwe_telemetry_stack import FweTelemetryStack

    with _stage_env(stage):
        return _template(FweTelemetryStack(App(), f"cms-{stage}-fwe-telemetry", env=_env()))


BUILDERS: dict = {
    "flink": build_flink,
    "lks": build_lks,
    "simulation": build_simulation,
    "commands": build_commands,
    "fleetwise": build_fleetwise,
}
