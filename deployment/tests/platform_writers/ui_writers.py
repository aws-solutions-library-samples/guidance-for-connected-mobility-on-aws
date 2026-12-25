# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Builders for the platform contract test (see __init__): the UI stack (writer ``ui``) and the Fleet Intelligence
analytics stack (writer ``ui-analytics``), each the real stack class synthesized alone.

Setup copied from ``stacks/tests/test_ui_stack_required_groups.py`` and
``stacks/tests/test_fleet_intelligence_analytics_recall_index_writer.py``.
"""
from __future__ import annotations

import os
from unittest import mock

_ACCOUNT = "123456789012"  # AWS documentation placeholder
_UI_REGION = "us-west-2"


def resolved_ui_template(ui_stack) -> dict:
    """The UI stack's template with its ``PlatformKeys`` nested stack's resources merged in, each nested-stack
    parameter ``Ref`` replaced by the expression the parent passes (so values compare with the parent's outputs)."""
    from aws_cdk.assertions import Template

    parent = Template.from_stack(ui_stack).to_json()
    nested = Template.from_stack(ui_stack.platform_keys_stack).to_json()
    stacks = {k: v for k, v in parent["Resources"].items()
              if v["Type"] == "AWS::CloudFormation::Stack" and k.startswith("PlatformKeys")}
    if len(stacks) != 1:
        raise AssertionError(f"expected one PlatformKeys nested stack, found {sorted(stacks)}")
    passed = next(iter(stacks.values()))["Properties"].get("Parameters", {})

    def resolve(value):
        if isinstance(value, dict):
            if set(value) == {"Ref"} and value["Ref"] in nested.get("Parameters", {}):
                return passed[value["Ref"]]
            return {k: resolve(v) for k, v in value.items()}
        if isinstance(value, list):
            return [resolve(v) for v in value]
        return value

    merged = dict(parent)
    merged["Resources"] = {**parent["Resources"], **resolve(nested["Resources"])}
    return merged


def _ui(stage: str) -> dict:
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template

    from stacks.ui_stack import UIStack

    with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": stage, "DRIVER_SELF_GUARD_ENABLED": "true"}):
        stack = UIStack(App(context={}), f"cms-{stage}-ui", env=Environment(account=_ACCOUNT, region=_UI_REGION))
        return resolved_ui_template(stack)


def _ui_analytics(stage: str) -> dict:
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template

    from stacks.fleet_intelligence_analytics_stack import FleetIntelligenceAnalyticsStack

    with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": stage}):
        stack = FleetIntelligenceAnalyticsStack(App(context={}), f"cms-{stage}-ui-analytics", stage=stage,
                                                owner_region=_UI_REGION,
                                                env=Environment(account=_ACCOUNT, region=_UI_REGION))
        return Template.from_stack(stack).to_json()


BUILDERS: dict = {"ui": _ui, "ui-analytics": _ui_analytics}
