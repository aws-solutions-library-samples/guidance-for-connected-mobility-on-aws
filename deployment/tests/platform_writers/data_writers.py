# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Builders for the platform contract test (see __init__): storage, data-processing, iot, msk,
telemetry-integration. Each synthesizes the real stack class alone; cross-stack inputs are imports/context fakes."""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

_DEPLOYMENT = Path(__file__).resolve().parents[2]
_ACCOUNT = "123456789012"
_REGION = "us-west-2"


@contextmanager
def _stage_env(stage: str):
    # Stacks read DEPLOYMENT_STAGE at synth and resolve assets relative to deployment/.
    cwd = os.getcwd()
    with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": stage}):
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


def build_storage(stage: str) -> dict:
    from aws_cdk import App
    from stacks.storage_stack import StorageStack

    with _stage_env(stage):
        return _template(StorageStack(App(), f"cms-{stage}-storage", env=_env()))


def build_data_processing(stage: str) -> dict:
    from aws_cdk import App
    from stacks.data_processing_stack import DataProcessingStack

    with _stage_env(stage):
        app = App(context={
            f"cms-{stage}-ui-user-pool-arn": f"arn:aws:cognito-idp:{_REGION}:{_ACCOUNT}:userpool/dummy",
        })
        return _template(DataProcessingStack(app, f"cms-{stage}-data-processing", env=_env()))


def build_iot(stage: str) -> dict:
    from aws_cdk import App
    from stacks.iot_stack import IoTStack

    with _stage_env(stage):
        return _template(IoTStack(App(), f"cms-{stage}-iot", env=_env()))


def build_msk(stage: str) -> dict:
    from aws_cdk import App
    from stacks.msk_stack import MSKStack

    with _stage_env(stage):
        return _template(MSKStack(App(), f"cms-{stage}-msk", env=_env()))


def build_telemetry_integration(stage: str) -> dict:
    from aws_cdk import App
    from stacks.telemetry_integration_stack import TelemetryIntegrationStack

    with _stage_env(stage):
        return _template(TelemetryIntegrationStack(App(), f"cms-{stage}-telemetry-integration", env=_env()))


BUILDERS: dict = {
    "storage": build_storage,
    "data-processing": build_data_processing,
    "iot": build_iot,
    "msk": build_msk,
    "telemetry-integration": build_telemetry_integration,
}
