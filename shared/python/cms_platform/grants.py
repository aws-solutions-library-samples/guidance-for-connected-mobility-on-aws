# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""IAM grant helpers (spec 2026-12-17-platform-core-modules, D7). Every statement names exact ARNs."""
from aws_cdk import ArnFormat, Stack
from aws_cdk import aws_iam as iam

from cms_platform import contract as contract_mod
from cms_platform.errors import PlatformContextError
from cms_platform.module import module_parameter_name
from cms_platform.platform import CmsPlatform


def parameter_arn(scope, parameter_name: str) -> str:
    """ARN of one SSM parameter. ``parameter_name`` starts with ``/``; the ARN must not double it."""
    if not parameter_name.startswith("/"):
        raise PlatformContextError(f"parameter name {parameter_name!r} must start with /")
    return Stack.of(scope).format_arn(
        service="ssm", resource="parameter", resource_name=parameter_name[1:],
        arn_format=ArnFormat.SLASH_RESOURCE_NAME,
    )


def grant_put_key(fn, platform: CmsPlatform, module_id: str, area: str, name: str) -> iam.PolicyStatement:
    """Give ``fn`` ``ssm:PutParameter`` on ``/platform/<stage>/modules/<module_id>/<area>/<name>`` only."""
    contract_mod.check_module_key(platform.contract, module_id, area, name)
    if getattr(fn, "role", None) is None:
        raise PlatformContextError("grant_put_key needs a function with an execution role")
    statement = iam.PolicyStatement(
        actions=["ssm:PutParameter"],
        resources=[parameter_arn(fn, module_parameter_name(platform, module_id, area, name))],
    )
    fn.add_to_role_policy(statement)
    return statement
