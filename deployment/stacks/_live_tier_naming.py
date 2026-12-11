# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Single source of truth for the live-tier IAM role names.

Spec: .kiro/specs/2026-10-04-cms-adp-convergence-stage2 Fix B2.

Why this module exists
----------------------
The LivePlanTable resource policy in ``storage_stack.py`` must name the exact
ARNs of the planner and dispatcher roles created in ``simulation_stack.py``.
If the two stacks build those names independently, they can silently drift: the
role gets one name, the policy exception lists another, and the Deny fires on
every live-tier write. One helper imported by both stacks makes the drift
impossible rather than merely tested for.

IAM is account-wide, not per-region, so the same role name collides on a
second-region deploy. Per the cross-region-namespace discipline
(~/.kiro/steering/cross-region-namespace.md) every IAM role MUST be a
deterministic function of {stage, account, region}.

Length budget
-------------
IAM role names are limited to 64 characters.
``cms-`` + stage + ``-live-tier-dispatcher-`` + region
  = 4 + stage + 22 + region
The longest stage in use is ``staging`` (7 chars) and the longest commercial
region name today is 14 characters (e.g. ``ap-northeast-1``).
Dispatcher: 4 + 7 + 22 + 14 = 47 chars  ✓
Planner:    4 + 7 + 19 + 14 = 44 chars  ✓

Both are well under 64.  A unit test pins the 64-char budget at 14 chars of
region (``test_storage_stack_live_plan.py``).
"""
from __future__ import annotations


def planner_role_name(stage: str, region: str) -> str:
    """IAM role name for the live-tier planner Lambda, e.g.
    ``cms-staging-live-tier-planner-us-west-2``."""
    return f"cms-{stage}-live-tier-planner-{region}"


def dispatcher_role_name(stage: str, region: str) -> str:
    """IAM role name for the live-tier dispatcher Lambda, e.g.
    ``cms-staging-live-tier-dispatcher-us-west-2``."""
    return f"cms-{stage}-live-tier-dispatcher-{region}"


def planner_role_arn_pattern(construct_id_storage: str) -> str:
    """``Fn.sub``-ready ARN for the planner role.

    ``construct_id_storage`` is the storage stack's construct id, which is
    ``cms-{stage}-storage``.  Strip the ``-storage`` suffix to get the prefix,
    then re-add the region and account via CloudFormation pseudo-parameters.
    The caller typically passes the storage stack's own ``construct_id``, which
    is the same as the stack name.

    Delegates to :func:`planner_role_name` so the ARN and the role name cannot
    drift independently.
    """
    stage_prefix = construct_id_storage[: -len("-storage")]  # e.g. cms-staging
    stage = stage_prefix[len("cms-"):]
    return (
        "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/"
        + planner_role_name(stage, "${AWS::Region}")
    )


def dispatcher_role_arn_pattern(construct_id_storage: str) -> str:
    """``Fn.sub``-ready ARN for the dispatcher role.

    See :func:`planner_role_arn_pattern` for the rationale.

    Delegates to :func:`dispatcher_role_name` so the ARN and the role name cannot
    drift independently.
    """
    stage_prefix = construct_id_storage[: -len("-storage")]
    stage = stage_prefix[len("cms-"):]
    return (
        "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/"
        + dispatcher_role_name(stage, "${AWS::Region}")
    )
