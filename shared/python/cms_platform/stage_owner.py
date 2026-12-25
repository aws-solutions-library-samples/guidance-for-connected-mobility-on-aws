# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""One owner Region per stage for the stage-wide us-east-1 stacks.

Copied unchanged from CMS ``deployment/stacks/_stage_owner.py`` (spec 2026-12-17-platform-core-modules, Group 2).

Spec ``.kiro/specs/2026-12-15-us-east-1-stage-owner`` (issues 2026-12-15-stage-only-us-east-1-stack-names and
2026-12-15-second-region-fi-shares-primary-caches).

``cms-<stage>-ui-waf``, ``cms-<stage>-ui-analytics`` and ``cms-<stage>-ota-detection-global`` live in us-east-1 and
are named by stage only, because what they hold is stage-wide: a CLOUDFRONT WebACL serves distributions from any
Region, ADP (which the analytics workgroup reads) is one per stage, and IAM events for the stage's roles arrive in
us-east-1 once. So exactly one Region, the stage's **owner**, deploys and tears them down:

* The owner comes from ``CMS_STAGE_OWNER_REGION`` (or context ``stageOwnerRegion``) and defaults to the deploying
  Region, so a single-Region deploy is unchanged. app.py puts it in context ``stageOwnerRegion`` before any stack.
* A **consumer** Region (deploying Region != owner) does not build the three stacks, so its ``cdk deploy --all`` and
  ``cdk destroy --all`` cannot reach them, and its Fleet Intelligence caches go under
  ``fleet-intelligence/regions/<region>/`` instead of the stage root (see :func:`fi_cache_folder`).
* Each of the three stacks carries an **owner lock** (:func:`add_owner_lock`) and termination protection. The lock is
  an inert, unattached IAM managed policy with a fixed name and ``Path=/cms-stage-owner/<owner>/``. ``Path`` changes
  require replacement and a custom-named resource cannot be replaced in place, so an update from an app that thinks
  another Region owns the stage (a second Region that never set ``CMS_STAGE_OWNER_REGION``) fails and rolls back.
"""
from __future__ import annotations

import os
import re

from aws_cdk import CfnResource, Stack, Token, aws_iam as iam
from constructs import Construct

CONTEXT_KEY = "stageOwnerRegion"
ENV_VAR = "CMS_STAGE_OWNER_REGION"
LOCK_ID = "StageOwnerRegionLock"
LOCK_PATH_ROOT = "/cms-stage-owner/"
CONSUMER_FOLDER_ROOT = "regions/"

# An AWS Region name: us-west-2, ap-southeast-7, us-gov-west-1, cn-northwest-1, eusc-de-east-1.
_REGION_SHAPE = re.compile(r"^[a-z]{2,4}(-[a-z]+)+-[0-9]+$")


def validate_region(region: str, what: str = "region") -> str:
    """Return ``region`` if it has the shape of an AWS Region name, else raise ``ValueError``."""
    if not isinstance(region, str) or not _REGION_SHAPE.match(region):
        raise ValueError(f"{what} must be an AWS Region name such as us-west-2; got {region!r}")
    return region


def resolve_owner_region(deploying_region: str, context_value: object = None, env: dict | None = None) -> str:
    """The stage's owner Region: context ``stageOwnerRegion``, else ``CMS_STAGE_OWNER_REGION``, else the deploying
    Region. Raises ``ValueError`` on a malformed value rather than treating it as "some other Region"."""
    env = os.environ if env is None else env
    value = context_value if context_value not in (None, "") else env.get(ENV_VAR) or deploying_region
    return validate_region(str(value), "stage owner Region")


def owner_region(scope: Construct, default: str | None = None) -> str:
    """The owner Region app.py put in context, else ``default`` (the D1 default: the deploying Region). Raises if
    both are missing: a stack that needs the owner must not guess."""
    value = scope.node.try_get_context(CONTEXT_KEY)
    if value in (None, ""):
        value = default
    if value in (None, ""):
        raise ValueError(f"context {CONTEXT_KEY!r} is not set (app.py sets it before building any stack)")
    return validate_region(str(value), "stage owner Region")


def deploying_region_and_owner(stack: Stack) -> tuple[str, str]:
    """``(region, owner)`` for a regional stack. An environment-agnostic stack (unresolved Region, unit tests only)
    is treated as the owner, which keeps today's names."""
    region = stack.region
    if Token.is_unresolved(region):
        return "us-east-1", "us-east-1"
    return region, owner_region(stack, default=region)


def fi_cache_folder(owner: str, region: str) -> str:
    """Folder under ``fleet-intelligence/`` for one Region's FI caches: ``""`` for the owner (the stage root, which
    AVX, the OTA API and the live checks read), ``regions/<region>/`` for a consumer."""
    validate_region(owner, "stage owner Region")
    validate_region(region)
    return "" if region == owner else f"{CONSUMER_FOLDER_ROOT}{region}/"


def lock_policy_name(stack_name: str) -> str:
    return f"{stack_name}-owner-lock"


def lock_path(owner: str) -> str:
    return f"{LOCK_PATH_ROOT}{validate_region(owner, 'stage owner Region')}/"


def add_owner_lock(stack: Stack, owner: str) -> iam.CfnManagedPolicy:
    """Add the owner lock to ``stack`` and make every other resource in it depend on the lock, so a refused update
    fails before anything else in the stack changes. Call after the stack's resources are built."""
    name = lock_policy_name(stack.stack_name)
    lock = iam.CfnManagedPolicy(
        stack,
        LOCK_ID,
        managed_policy_name=name,
        path=lock_path(owner),
        description=(
            f"Owner lock for {stack.stack_name}: this stage's us-east-1 stacks are owned by {owner}. Unattached and "
            "grants nothing. Changing the Path is refused by CloudFormation (custom-named replacement)."
        ),
        policy_document={
            "Version": "2012-10-17",
            "Statement": [{
                "Sid": "InertOwnerLock",
                "Effect": "Deny",
                "Action": "sts:AssumeRole",
                "Resource": f"arn:{stack.partition}:iam::{stack.account}:role/{name}-none",
            }],
        },
    )
    for child in stack.node.children:
        if child is lock:
            continue
        for resource in child.node.find_all():
            if isinstance(resource, CfnResource) and resource is not lock:
                resource.add_dependency(lock)
    return lock
