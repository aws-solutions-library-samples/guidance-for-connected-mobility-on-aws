# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""CampaignStatusStack — per-car campaign status table (spec D6).

Creates ``cms-{stage}-vehicle-campaign-status`` with:
  pk=vehicleId (S), sk=sk (S)
  GSI campaignId-index (pk=campaignId ALL)
  PAY_PER_REQUEST · PITR · TTL=ttl · AWS_MANAGED encryption · RETAIN

No IAM grants here — the Flink and other roles grant against this table's
ARN (exported as a stack property) in their respective stacks.
"""
from __future__ import annotations

import os

from aws_cdk import (
    CfnOutput,
    RemovalPolicy,
    Stack,
    aws_dynamodb as dynamodb,
)
from constructs import Construct


class CampaignStatusStack(Stack):
    """Per-car campaign status table (spec 2026-12-01-fwe-per-model-manifests § D6)."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        stage: str | None = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        stage = stage or os.environ.get("DEPLOYMENT_STAGE", "dev")

        # ── Vehicle-campaign status table (spec D6) ───────────────────────
        # Tracks per-car campaign sync state.  Unbounded by the 400-KB item
        # limit that would affect the top-level campaigns row's carSync map.
        # Encryption matches the other new CMS tables
        # (connected_services_consumer_stack.py: TableEncryption.AWS_MANAGED).
        self._status_table = dynamodb.Table(
            self,
            "VehicleCampaignStatusTable",
            table_name=f"cms-{stage}-vehicle-campaign-status",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING,
            ),
            sort_key=dynamodb.Attribute(
                name="sk",
                type=dynamodb.AttributeType.STRING,
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True,
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            time_to_live_attribute="ttl",
        )

        # GSI: one campaign's cars — used by the coverage view (spec D6).
        self._status_table.add_global_secondary_index(
            index_name="campaignId-index",
            partition_key=dynamodb.Attribute(
                name="campaignId",
                type=dynamodb.AttributeType.STRING,
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # Convenience outputs for operator discoverability.
        CfnOutput(self, "VehicleCampaignStatusTableName", value=self._status_table.table_name)
        CfnOutput(self, "VehicleCampaignStatusTableArn", value=self._status_table.table_arn)

    # ── Public properties consumed by grant calls in other stacks ─────────

    @property
    def table_name(self) -> str:
        """Logical table name, e.g. ``cms-staging-vehicle-campaign-status``."""
        return self._status_table.table_name

    @property
    def table_arn(self) -> str:
        """Full table ARN for use in IAM grant policies."""
        return self._status_table.table_arn
