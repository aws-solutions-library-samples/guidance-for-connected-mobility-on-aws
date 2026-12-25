"""
Flink Stack - Stream processing applications with MSK integration
"""

import os
from pathlib import Path

import yaml
from aws_cdk import (
    Stack,
    aws_iam as iam,
    aws_s3 as s3,
    aws_s3_deployment as s3deploy,
    aws_dynamodb as dynamodb,
    aws_ec2 as ec2,
    aws_lambda as lambda_,
    aws_logs as logs,
    aws_kinesisanalyticsv2 as kinesisanalytics,
    CfnOutput,
    RemovalPolicy,
    Duration,
    Fn
)
import aws_cdk.aws_kinesisanalytics_flink_alpha as flink
from constructs import Construct
from typing import Dict

from stacks._catalog_grants import EVENT_CATALOG_WRITE_ACTIONS
from stacks import flink_code_pins
from stacks import _platform_keys
# OTA pure name helpers and constants only; no OtaStack reference (spec 2026-12-10-sdv-ota-v1a).
from stacks.ota_stack import (
    CONTROL_TOPIC, DDB_WRITE_ACTIONS, OFFER_TOPIC_RESOURCE, campaigns_table_name, sw_bundles_table_name,
    sw_catalog_table_name,
)
from stacks.ota_stack import api_function_name as ota_api_function_name


def flink_alarms_topic_export(stage: str) -> str:
    """Export name of the ``cms-<stage>-flink-alarms`` topic ARN. ConnectorStack imports it for its OEM1 alarms."""
    return f"cms-{stage}-flink-alarms-topic-arn"


class FlinkStack(Stack):
    
    def __init__(self, scope: Construct, construct_id: str, 
                 storage_tables: Dict[str, dynamodb.Table], 
                 msk_stack=None, 
                 msk_cluster_arn: str = None,
                 msk_vpc_id: str = None,
                 msk_security_group_id: str = None,
                 msk_subnet_ids: list = None,
                 flink_alarm_email: str = None,
                 code_pins: "dict[str, flink_code_pins.Pin] | None" = None,
                 **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # Load fwe_lake.yaml for settings that apply to the live Flink apps
        # whether or not the lake stack is deployed (e.g. late_upload_threshold_seconds
        # for FWTelemetryProcessor is a live-path guard, not a lake feature).
        _fwe_lake_yaml = (Path(__file__).resolve().parent.parent
                          / "config" / "fwe_lake.yaml")
        with open(_fwe_lake_yaml) as _fh:
            _fwe_lake_cfg = yaml.safe_load(_fh)
        _late_upload_threshold_seconds = str(
            _fwe_lake_cfg["late_upload_threshold_seconds"]
        )
        # D6 / T8.1: live-path car-time guard window for EventDrivenTelemetryProcessor.
        # Read from fwe_lake.yaml key live_max_age_seconds (KeyError on rename — review G6-8).
        _live_max_age_seconds = str(
            _fwe_lake_cfg["live_max_age_seconds"]
        )
        
        # Get VPC - prioritize hardcoded MSK values, then MSK stack, then default VPC
        if msk_vpc_id and msk_security_group_id and msk_subnet_ids:
            # Use hardcoded MSK VPC values (highest priority)
            self.vpc = ec2.Vpc.from_lookup(self, "DefaultVPC", is_default=True)  # For stack resources
            subnets = self.vpc.private_subnets if self.vpc.private_subnets else self.vpc.public_subnets
            msk_security_group = None  # Not needed for hardcoded approach
            msk_available = True
            print(f"✅ Using hardcoded MSK VPC: {msk_vpc_id}")
        elif msk_stack:
            # MSK stack passed as parameter (full deployment)
            self.vpc = msk_stack.vpc
            subnets = self.vpc.private_subnets if self.vpc.private_subnets else self.vpc.public_subnets
            msk_security_group = msk_stack.msk_security_group
            msk_available = True
        elif msk_cluster_arn:
            # MSK cluster ARN provided - use CloudFormation imports for VPC config
            stage = construct_id.split('-')[1]  # Extract 'dev' from 'cms-dev-flink'
            
            # Use default VPC for the Flink stack itself, but configure applications with MSK VPC
            self.vpc = ec2.Vpc.from_lookup(self, "DefaultVPC", is_default=True)
            subnets = self.vpc.private_subnets if self.vpc.private_subnets else self.vpc.public_subnets
            
            # Create a placeholder security group (won't be used in VPC config)
            msk_security_group = ec2.SecurityGroup(
                self, "FlinkSecurityGroup",
                vpc=self.vpc,
                description="Security group for Flink applications",
                allow_all_outbound=True
            )
            
            # Store MSK configuration for use in application VPC config
            self.msk_vpc_id = Fn.import_value(f"cms-{stage}-msk-vpc-id")
            self.msk_sg_id = Fn.import_value(f"cms-{stage}-msk-security-group-id")
            self.msk_subnet_ids = Fn.split(",", Fn.import_value(f"cms-{stage}-msk-private-subnet-ids"))
            
            msk_available = True
        else:
            # No MSK configuration - use default VPC
            self.vpc = ec2.Vpc.from_lookup(self, "DefaultVPC", is_default=True)
            subnets = self.vpc.private_subnets if self.vpc.private_subnets else self.vpc.public_subnets
            # Create a basic security group for Flink
            msk_security_group = ec2.SecurityGroup(
                self, "FlinkSecurityGroup",
                vpc=self.vpc,
                description="Security group for Flink applications",
                allow_all_outbound=True
            )
            msk_available = False
        
        if len(subnets) < 2:
            subnets = self.vpc.public_subnets + self.vpc.private_subnets

        # One-shot BOOTSTRAP_SERVERS warning — fires ONCE per FlinkStack
        # construction (i.e. once per `cdk deploy <stack>` regardless of which
        # stack is being deployed) when MSK is available but the env var is
        # unset. Previously this printed inside create_flink_app_config which
        # fires 9× per cdk synth (once per Flink app) — across `make deploy-all`
        # that compounded to ~80 prints. Operators who hit a real misconfig
        # still see the breadcrumb, but the noise floor is dramatically lower.
        if msk_available and not os.environ.get("BOOTSTRAP_SERVERS"):
            print(
                f"⚠️  {construct_id}: BOOTSTRAP_SERVERS unset; Flink apps will "
                "render with empty bootstrap.servers. Use `make phase4` / "
                "`make deploy-flink` (auto-resolves). See "
                "issues/2026-06-11-flink-stack-deploy-blockers."
            )

        # S3 bucket for Flink JARs
        self.jar_bucket = s3.Bucket(
            self, "FlinkJarBucket",
            versioned=True,
            removal_policy=RemovalPolicy.DESTROY,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True
        )

        # Least-privilege operator role for generate_decoder_manifest.py.
        # issue: 2026-12-08-decoder-manifest-table-pitr-operator-role
        # IAM role names are account-global; the region suffix prevents collisions on
        # multi-region deploys (cross-region-namespace-discipline).
        _manifest_stage = construct_id.replace("-flink", "").split("-", 1)[-1]
        _manifest_role = iam.Role(
            self, "DecoderManifestOperatorRole",
            role_name=f"cms-{_manifest_stage}-decoder-manifest-operator-{self.region}",
            assumed_by=iam.AccountRootPrincipal(),
            max_session_duration=Duration.hours(1),
            description=(
                "Least-privilege role for generate_decoder_manifest.py. "
                "Covers all modes: default snapshot, --snapshot-only, --check, --dry-run, "
                "--publish-pointer, --rollback, --unpublish. "
                "The pointer modes run fwe_manifest_move_guard which reads telemetry, "
                "vehicles, live-plan, model-manifest tables and the ECS simulation cluster."
            ),
            inline_policies={
                "ManifestWork": iam.PolicyDocument(statements=[
                    # 1. DynamoDB CRUD on the decoder-manifest table
                    iam.PolicyStatement(
                        actions=["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
                                 "dynamodb:DeleteItem", "dynamodb:Query"],
                        resources=[
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{_manifest_stage}-decoder-manifest"
                        ],
                    ),
                    # 2. Scan on the signal catalog (read the full catalog for manifest generation)
                    iam.PolicyStatement(
                        actions=["dynamodb:Scan"],
                        resources=[
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{_manifest_stage}-signal-catalog"
                        ],
                    ),
                    # 3. S3 read/write of manifest objects in the Flink jar bucket
                    iam.PolicyStatement(
                        actions=["s3:GetObject", "s3:PutObject"],
                        resources=[
                            self.jar_bucket.arn_for_objects("fwe-manifests/*"),
                        ],
                    ),
                    # 4. DescribeStacks on this stack (generate_decoder_manifest.py uses it
                    #    to discover the jar bucket name from CloudFormation outputs)
                    iam.PolicyStatement(
                        actions=["cloudformation:DescribeStacks"],
                        resources=[
                            f"arn:aws:cloudformation:{self.region}:{self.account}:stack/{construct_id}/*"
                        ],
                    ),
                    # 5. Guard read: telemetry query (--publish-pointer/--rollback/--unpublish)
                    #    fwe_manifest_move_guard_clients._Clients.observed_signal_ids:219
                    iam.PolicyStatement(
                        actions=["dynamodb:Query"],
                        resources=[
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{_manifest_stage}-storage-telemetry"
                        ],
                    ),
                    # 6. Guard read: vehicles scan + get (cached Scan in _get_all_vehicle_vins:306;
                    #    GetItem in _resolve_sync_id:432)
                    iam.PolicyStatement(
                        actions=["dynamodb:GetItem", "dynamodb:Scan"],
                        resources=[
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{_manifest_stage}-storage-vehicles"
                        ],
                    ),
                    # 7. Guard read: live-tier roster query (_get_live_vins:390)
                    iam.PolicyStatement(
                        actions=["dynamodb:Query"],
                        resources=[
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{_manifest_stage}-storage-live-plan"
                        ],
                    ),
                    # 8. Guard read: model-manifest scan (_get_all_model_manifests:408)
                    iam.PolicyStatement(
                        actions=["dynamodb:Scan"],
                        resources=[
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{_manifest_stage}-model-manifest"
                        ],
                    ),
                    # 9. Guard read: list RUNNING fwe-agent tasks on the simulation cluster
                    #    (_get_running_vins:340). ListTasks authorizes against the container-instance
                    #    resource type, not the cluster (Service Authorization Reference, ECS), so it is
                    #    scoped by the ecs:cluster condition, as simulation_stack.py's FWE agent role does.
                    iam.PolicyStatement(
                        actions=["ecs:ListTasks"],
                        resources=["*"],
                        conditions={"ArnEquals": {
                            "ecs:cluster": f"arn:aws:ecs:{self.region}:{self.account}:cluster/cms-{_manifest_stage}-simulation"
                        }},
                    ),
                    # 10. Guard read: describe task details to extract VEHICLE_NAME
                    #     (_get_running_vins:349); resource = task ARNs in the cluster
                    iam.PolicyStatement(
                        actions=["ecs:DescribeTasks"],
                        resources=[
                            f"arn:aws:ecs:{self.region}:{self.account}:task/cms-{_manifest_stage}-simulation/*"
                        ],
                    ),
                ])
            },
        )
        CfnOutput(self, "DecoderManifestOperatorRoleArn", value=_manifest_role.role_arn)

        # Upload real Flink JAR file
        jar_s3_key = "jars/cms-telemetry-processor-1.0.0.zip"
        
        # prune=False (spec 2026-12-21-flink-code-pins): the default prune deletes every other key under jars/, and
        # on this versioned bucket that put delete markers on the per-app keys live apps run (-p386-maint, -p387-oem;
        # p457 removed them). Nothing here deletes a JAR. test_flink_code_pins.py pins it.
        s3deploy.BucketDeployment(
            self, "FlinkJarDeployment",
            sources=[s3deploy.Source.asset("../modules/flink/target", exclude=["**", "!cms-telemetry-processor-1.0.0.zip"])],
            destination_bucket=self.jar_bucket,
            destination_key_prefix="jars/",
            prune=False,
        )

        # IAM role for Flink applications (matches working target account)
        # No Secrets Manager policy: every Flink app authenticates to MSK with IAM
        # (sasl.mechanism AWS_MSK_IAM) and no Flink code reads a secret. The AWS managed
        # `SecretsManagerReadWrite` this role carried gave all ten apps read and write on
        # every secret in the account (issues/2026-12-08-catalog-write-and-flink-role-grants/).
        # No `AmazonVPCFullAccess` either: the inline ec2 statement below carries
        # exactly the ten actions a VPC Flink app needs.
        # No `AmazonKinesisAnalyticsFullAccess` (issue 2026-12-14-flink-role-kinesisanalytics-full-access):
        # it gave code in every app on this role kinesisanalytics:* on * (update, stop, delete any app and
        # its snapshots), kinesis Create/DeleteStream and iam:PassRole. The apps make no kinesisanalytics,
        # kinesis, firehose or iam calls (application properties come from a local file via
        # KinesisAnalyticsRuntime; IAM Access Advisor on the staging role showed none of the four services
        # ever authenticated, 2026-12-14). Managed Flink's control plane runs as the service, not as this
        # role, and CloudFormation passes the role with the deploy role's own iam:PassRole. So nothing
        # replaces it, and DenyFlinkControlPlane / DenyPassRole below keep a later grant from reopening it.
        self.flink_role = iam.Role(
            self, "FlinkExecutionRole",
            assumed_by=iam.ServicePrincipal("kinesisanalytics.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name("CloudWatchAgentServerPolicy")
            ]
        )
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                sid="DenyFlinkControlPlane",
                effect=iam.Effect.DENY,
                actions=["kinesisanalytics:*"],
                resources=["*"],
            )
        )
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                sid="DenyPassRole",
                effect=iam.Effect.DENY,
                actions=["iam:PassRole"],
                resources=["*"],
            )
        )
        
        # Add comprehensive MSK access policy (matches FlinkMSKAccess from target account)
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "kafka-cluster:Connect",
                    "kafka-cluster:AlterCluster",
                    "kafka-cluster:DescribeCluster",
                    "kafka-cluster:CreateTopic",
                    "kafka-cluster:DeleteTopic", 
                    "kafka-cluster:DescribeTopic",
                    "kafka-cluster:AlterTopic",
                    "kafka-cluster:DescribeTopicDynamicConfiguration",
                    "kafka-cluster:AlterTopicDynamicConfiguration",
                    "kafka-cluster:WriteData", 
                    "kafka-cluster:ReadData",
                    "kafka-cluster:AlterGroup",
                    "kafka-cluster:DescribeGroup",
                    "kafka:DescribeCluster",
                    "kafka:DescribeClusterV2",
                    "kafka:GetBootstrapBrokers",
                    "kafka:ListClusters"
                ],
                resources=["*"]
            )
        )
        
        # Add enhanced VPC access policy (matches EnhancedFlinkVPCAccess from target account)
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "ec2:CreateNetworkInterface",
                    "ec2:DeleteNetworkInterface", 
                    "ec2:DescribeNetworkInterfaces",
                    "ec2:DescribeVpcs",
                    "ec2:DescribeSubnets",
                    "ec2:DescribeSecurityGroups",
                    "ec2:DescribeDhcpOptions",
                    "ec2:CreateNetworkInterfacePermission",
                    "ec2:AttachNetworkInterface",
                    "ec2:DetachNetworkInterface"
                ],
                resources=["*"]
            )
        )
        
        # Add CloudWatch logs permissions for Flink applications
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                    "logs:DescribeLogGroups",
                    "logs:DescribeLogStreams"
                ],
                resources=[
                    f"arn:aws:logs:{self.region}:{self.account}:log-group:/aws/kinesis-analytics/*"
                ]
            )
        )
        
        # No S3 delete on the JAR bucket (issue 2026-12-14-flink-role-jar-version-delete).
        # Managed Flink keeps checkpoints and snapshots in service storage, no Flink code
        # writes or deletes objects here, and the role can't put to this bucket either.
        # An s3:DeleteObjectVersion here let any app on this role delete the jars/
        # versions that snapshot-and-restore rollbacks pin (UpdateApplication
        # ObjectVersionUpdate). test_flink_stack_jar_bucket_no_delete.py pins it.

        # Add S3 PutObject permission for OEM transform DLQ — scoped to dlq/oem/* prefix only.
        # Way B refactor (spec 2026-06-05-cms-oem1-connector-flink-shape-mismatch): the
        # OEMTelemetryProcessor.writeToS3DLQ writes transform-failure objects under
        # `dlq/oem/<timestamp>-<uuid>.json` to the transform-manifests bucket. Without this
        # grant the put fails with `not authorized to perform: s3:PutObject`, swallowing
        # transform-failure visibility.
        _deployment_stage_for_dlq = construct_id.replace('-flink', '').split('-', 1)[-1]
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["s3:PutObject"],
                resources=[
                    f"arn:aws:s3:::cms-{_deployment_stage_for_dlq}-transform-manifests-{self.region}-{self.account}/dlq/oem/*"
                ]
            )
        )

        
        # Add specific MSK cluster permissions if MSK is available
        if msk_available:
            try:
                cluster_arn = Fn.import_value(f"cms-{construct_id.split('-')[1]}-msk-cluster-arn")
                self.flink_role.add_to_policy(
                    iam.PolicyStatement(
                        effect=iam.Effect.ALLOW,
                        actions=[
                            "kafka-cluster:Connect",
                            "kafka-cluster:AlterCluster",
                            "kafka-cluster:DescribeCluster",
                            "kafka-cluster:CreateTopic",
                            "kafka-cluster:DeleteTopic", 
                            "kafka-cluster:DescribeTopic",
                            "kafka-cluster:AlterTopic",
                            "kafka-cluster:DescribeTopicDynamicConfiguration",
                            "kafka-cluster:AlterTopicDynamicConfiguration",
                            "kafka-cluster:WriteData",
                            "kafka-cluster:ReadData", 
                            "kafka-cluster:AlterGroup",
                            "kafka-cluster:DescribeGroup"
                        ],
                        resources=[
                            cluster_arn,
                            f"{cluster_arn}/topic/*",
                            f"{cluster_arn}/group/*"
                        ]
                    )
                )
                # T3.3 — scoped subscriber grant for cs-product-meridian-ev.
                # D4 (spec 2026-09-12-cs-simulator-oem2-manifest-path): subscriber
                # principals receive ReadData on exactly their product topic and
                # DescribeGroup/AlterGroup on exactly their own consumer group.
                # No wildcard, no DeleteTopic, no AlterCluster, no cluster ARN.
                # The processor's own broad grant above (topic/*, group/*) MUST
                # remain unchanged — pattern subscription calls AdminClient.listTopics()
                # + describeTopics() cluster-wide, so narrowing it silently resolves
                # the pattern to an empty set (tech-findings.md finding A1).
                self.flink_role.add_to_policy(
                    iam.PolicyStatement(
                        sid="CsProductMeridianEvSubscriberAccess",
                        effect=iam.Effect.ALLOW,
                        actions=[
                            "kafka-cluster:ReadData",
                        ],
                        resources=[
                            f"{cluster_arn}/topic/cs-product-meridian-ev",
                        ]
                    )
                )
                self.flink_role.add_to_policy(
                    iam.PolicyStatement(
                        sid="CsProductMeridianEvConsumerGroupAccess",
                        effect=iam.Effect.ALLOW,
                        actions=[
                            "kafka-cluster:DescribeGroup",
                            "kafka-cluster:AlterGroup",
                        ],
                        resources=[
                            f"{cluster_arn}/group/oem-telemetry-processor",
                        ]
                    )
                )
            except Exception as e:
                print(f"Could not import MSK cluster ARN: {e}")
        
        # Add DynamoDB permissions for all tables
        for table in storage_tables.values():
            if hasattr(table, 'grant_read_write_data'):
                table.grant_read_write_data(self.flink_role)
        
        # Add explicit DynamoDB permissions for storage tables
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "dynamodb:PutItem",
                    "dynamodb:GetItem",
                    "dynamodb:UpdateItem",
                    "dynamodb:DeleteItem",
                    "dynamodb:Query",
                    "dynamodb:Scan",
                    "dynamodb:BatchGetItem",
                    "dynamodb:BatchWriteItem"
                ],
                resources=[
                    f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-*-storage-*",
                    f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-*-storage-*/index/*",
                    f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-*-signal-catalog",
                    f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-*-signal-catalog/index/*",
                    f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-*-campaigns",
                    f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-*-campaigns/index/*",
                ]
            )
        )
        
        # The event catalog decides which readings raise alerts and how severe they are
        # (severity 4 = stop driving). Flink only reads it (EventCatalogEvaluator,
        # SafetyProcessor and MaintenanceProcessor Scan/GetItem); its writers are the seed
        # scripts, run with operator credentials. Read-only here, and an explicit Deny so a
        # later wildcard grant on this shared role can't reopen writes
        # (issues/2026-12-08-catalog-write-and-flink-role-grants/).
        _event_catalog_arns = [
            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-*-event-catalog",
            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-*-event-catalog/index/*",
        ]
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                sid="FlinkEventCatalogRead",
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan", "dynamodb:BatchGetItem"],
                resources=_event_catalog_arns,
            )
        )
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                sid="DenyEventCatalogWrite",
                effect=iam.Effect.DENY,
                actions=EVENT_CATALOG_WRITE_ACTIONS,
                resources=_event_catalog_arns,
            )
        )

        # OTA (spec 2026-12-10-sdv-ota-v1a, S1, S12, S18, D29): OtaStack's own roles are the only
        # offer publishers, ota-control writers, campaign-table writers and signers. This shared role
        # holds kafka-cluster/DynamoDB wildcards, so unconditioned
        # Denies take exactly the OTA resources back out (D26 C1.3). No app on this role publishes
        # offers, touches ota-control, writes the OTA campaigns table or signs (OtaSyncProcessor and
        # OtaStatusProcessor run on their own OtaStack roles).
        _ota_stage = construct_id.replace("-flink", "").split("-", 1)[-1]
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                sid="DenyOtaOfferPublish",
                effect=iam.Effect.DENY,
                actions=["iot:Publish"],
                resources=[f"arn:aws:iot:{self.region}:{self.account}:{OFFER_TOPIC_RESOURCE}"],
            )
        )
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                sid="DenyOtaControlWriteAndAdmin",
                effect=iam.Effect.DENY,
                actions=["kafka-cluster:WriteData", "kafka-cluster:CreateTopic", "kafka-cluster:AlterTopic",
                         "kafka-cluster:AlterTopicDynamicConfiguration", "kafka-cluster:DeleteTopic"],
                resources=[f"arn:aws:kafka:{self.region}:{self.account}:topic/*/*/{CONTROL_TOPIC}"],
            )
        )
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                sid="DenyOtaCampaignsWrite",
                effect=iam.Effect.DENY,
                actions=list(DDB_WRITE_ACTIONS),
                resources=[f"arn:aws:dynamodb:{self.region}:{self.account}:table/"
                           f"{campaigns_table_name(_ota_stage)}"],
            )
        )
        # Security cycle 1 (cdk W1): the software bundles and catalog tables get the same writer-set closure; this
        # shared role's table/cms-<stage>-* write grants must not reach them.
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                sid="DenyOtaSoftwareTablesWrite",
                effect=iam.Effect.DENY,
                actions=list(DDB_WRITE_ACTIONS),
                resources=[f"arn:aws:dynamodb:{self.region}:{self.account}:table/{sw_bundles_table_name(_ota_stage)}",
                           f"arn:aws:dynamodb:{self.region}:{self.account}:table/{sw_catalog_table_name(_ota_stage)}"],
            )
        )
        # Security cycle 1 (cdk W3): this role's AWS-managed policies count as * on * (D31); a direct invoke of the OTA
        # API function could forge the API Gateway authorizer claims of two approvers.
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                sid="DenyOtaApiInvoke",
                effect=iam.Effect.DENY,
                actions=["lambda:InvokeFunction", "lambda:InvokeAsync"],
                resources=[f"arn:aws:lambda:{self.region}:{self.account}:function:{ota_api_function_name(_ota_stage)}",
                           f"arn:aws:lambda:{self.region}:{self.account}:function:{ota_api_function_name(_ota_stage)}:*"],
            )
        )
        # Security cycle 2 (cdk W-A): MSK IAM authorizes CreateAcls/DeleteAcls with AlterCluster, so this role could delete
        # the ota-control SCRAM DENY ACL (OtaStack's OtaKafkaAclRole is the only ACL writer). No Flink app calls it.
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                sid="DenyKafkaAclAdmin",
                effect=iam.Effect.DENY,
                actions=["kafka-cluster:AlterCluster"],
                resources=[f"arn:aws:kafka:{self.region}:{self.account}:cluster/*/*", "*"],
            )
        )
        self.flink_role.add_to_policy(
            iam.PolicyStatement(
                sid="DenyKmsSign",
                effect=iam.Effect.DENY,
                actions=["kms:Sign"],
                resources=["*"],
            )
        )

        # Add S3 permissions for JAR bucket
        self.jar_bucket.grant_read(self.flink_role)
        
        # CloudWatch Log Groups for all Flink applications
        self.event_driven_telemetry_log_group = logs.LogGroup(
            self, "EventDrivenTelemetryProcessorLogGroup",
            log_group_name=f"/aws/kinesis-analytics/{construct_id}-event-driven-telemetry-processor",
            removal_policy=RemovalPolicy.RETAIN
        )
        
        self.oem_telemetry_log_group = logs.LogGroup(
            self, "OEMTelemetryProcessorLogGroup",
            log_group_name=f"/aws/kinesis-analytics/{construct_id}-oem-telemetry-processor",
            removal_policy=RemovalPolicy.RETAIN
        )

        self.fw_telemetry_log_group = logs.LogGroup(
            self, "FWTelemetryProcessorLogGroup",
            log_group_name=f"/aws/kinesis-analytics/{construct_id}-fw-telemetry-processor",
            removal_policy=RemovalPolicy.DESTROY,
            retention=logs.RetentionDays.TWO_WEEKS,
        )
        
        self.simulator_preprocessor_log_group = logs.LogGroup(
            self, "SimulatorPreprocessorLogGroup",
            log_group_name=f"/aws/kinesis-analytics/{construct_id}-simulator-preprocessor",
            removal_policy=RemovalPolicy.DESTROY,
            retention=logs.RetentionDays.TWO_WEEKS,
        )
        
        self.telemetry_enhanced_log_group = logs.LogGroup(
            self, "TelemetryEnhancedLogGroup",
            log_group_name=f"/aws/kinesis-analytics/{construct_id}-telemetry-enhanced-final",
            removal_policy=RemovalPolicy.RETAIN
        )
        
        self.trip_log_group = logs.LogGroup(
            self, "TripProcessorLogGroup", 
            log_group_name=f"/aws/kinesis-analytics/{construct_id}-trip-processor",
            removal_policy=RemovalPolicy.RETAIN
        )
        
        self.safety_log_group = logs.LogGroup(
            self, "SafetyProcessorLogGroup",
            log_group_name=f"/aws/kinesis-analytics/{construct_id}-safety-processor", 
            removal_policy=RemovalPolicy.RETAIN
        )
        
        self.maintenance_log_group = logs.LogGroup(
            self, "MaintenanceProcessorLogGroup",
            log_group_name=f"/aws/kinesis-analytics/{construct_id}-maintenance-processor",
            removal_policy=RemovalPolicy.RETAIN
        )

        # T3.3 — critical-event-engine has its own CWL log group (RETAIN: episodes are
        # the durable truth; logs help diagnose write failures and checkpoint issues).
        self.critical_event_engine_log_group = logs.LogGroup(
            self, "CriticalEventEngineLogGroup",
            log_group_name=f"/aws/kinesis-analytics/{construct_id}-critical-event-engine",
            removal_policy=RemovalPolicy.RETAIN,
        )

        # campaign-sync-processor is managed by the fleetwise stack
        
        # Create log streams for each log group
        for log_group in [self.event_driven_telemetry_log_group, self.oem_telemetry_log_group,
                         self.fw_telemetry_log_group, self.simulator_preprocessor_log_group,
                         self.telemetry_enhanced_log_group, 
                         self.trip_log_group, self.safety_log_group, self.maintenance_log_group,
                         self.critical_event_engine_log_group]:
            logs.LogStream(
                self, f"{log_group.node.id}Stream",
                log_group=log_group,
                log_stream_name="kinesis-analytics-log-stream",
                removal_policy=RemovalPolicy.RETAIN
            )
        
        # Create VPC configuration once for all applications (BEFORE the nested function)
        vpc_configuration_for_apps = None
        if msk_available:
            if msk_stack:
                # Use MSK stack subnets and security group
                vpc_configuration_for_apps = {
                    "SubnetIds": [subnet.subnet_id for subnet in subnets[:2]],
                    "SecurityGroupIds": [msk_security_group.security_group_id]
                }
            elif hasattr(self, 'msk_vpc_id'):
                # Use imported MSK VPC configuration
                vpc_configuration_for_apps = {
                    "SubnetIds": [
                        Fn.select(0, self.msk_subnet_ids),
                        Fn.select(1, self.msk_subnet_ids)
                    ],
                    "SecurityGroupIds": [self.msk_sg_id]
                }
            elif msk_vpc_id and msk_security_group_id and msk_subnet_ids:
                # Standalone-deploy path: app.py propagated MSK_VPC_ID /
                # MSK_SECURITY_GROUP_ID / MSK_SUBNET_IDS env vars (from
                # `make deploy-flink` resolving `aws cloudformation
                # describe-stacks cms-{stage}-msk` outputs). Without this
                # branch, FlinkStack's first __init__ branch (line ~38)
                # sets msk_available=True from the env vars but the apps
                # render with `vpc_configurations=None` — Flink jobs come
                # up healthy in CFN's view but get IMMEDIATELY DISCONNECTED
                # from MSK brokers (port 9098 reachable from default VPC,
                # but TLS/IAM handshake fails or the connection is dropped
                # mid-handshake) → SourceCoordinator triggers job failover
                # in a tight loop. Hit on 2026-06-12 12:30 EDT during the
                # v0.2.3 publish-gate cycle (issues/2026-06-11-flink-stack-deploy-blockers
                # § "VPC config stripped on deploy-flink path").
                vpc_configuration_for_apps = {
                    "SubnetIds": msk_subnet_ids[:2],
                    "SecurityGroupIds": [msk_security_group_id]
                }
        
        # Common application configuration (matching flinkSetup.md requirements)
        def create_flink_app_config(processor_type: str, additional_properties: Dict[str, str] = None, parallelism: int = 1):
            """
            Construct a typed ApplicationConfigurationProperty for Flink apps.
            
            Returns a kinesisanalytics.CfnApplication.ApplicationConfigurationProperty instance.
            8 Flink apps use this helper (not CriticalEventEngine): 7 directly (OEM, FW, SimulatorPreprocessor, 
            TelemetryEnhanced, Trip, Safety, Maintenance) and EventDriven via 
            additional_properties override of auto.offset.reset + KAFKA_TOPIC + group.id + TABLE_NAME.
            
            Type-safety prevents silent-drop regression (PascalCase dict keys silently dropped by jsii).
            Canonical typed-property pattern: see docs/tech.md § (c.1).
            Spec history: 2026-06-08-cms-flink-cfn-config-keys-fix.
            """
            base_properties = {
                "PROCESSOR_TYPE": processor_type,
                "auto.offset.reset": "latest",
                "enable.auto.commit": "false",
                "aws.region": self.region,
                # When deploying against an existing MSK cluster (MSK_CLUSTER_ARN set),
                # app.py leaves msk_stack=None, so fall back to the REDIS_ENDPOINT env
                # var. Without this, REDIS_ENDPOINT renders "" and CFN rejects the
                # change set (minLength:1) for every Flink app — which is why staging's
                # flink stack could never be redeployed to pick up DECODER_TABLE.
                "REDIS_ENDPOINT": (msk_stack.redis_endpoint if msk_stack
                                   else os.environ.get("REDIS_ENDPOINT", "")),
            }
            
            # Add MSK configuration only if MSK is available
            if msk_available:
                # bootstrap.servers must be resolved at deploy time. AWS::MSK::Cluster
                # does not expose broker endpoints as a CFN attribute (only via the
                # `kafka:GetBootstrapBrokers` API), so we receive it from the
                # Makefile, which resolves it via:
                #   aws kafka get-bootstrap-brokers --cluster-arn $MSK_CLUSTER_ARN \
                #     --query 'BootstrapBrokerStringSaslIam' --output text
                # and exports it for both `phase4` (deploy-all path) and
                # `deploy-flink` (standalone path). Mirrors the REDIS_ENDPOINT
                # pattern above (line ~409). Fail-loud if missing — silently
                # rendering "" here ships a Flink app that crash-loops on the
                # `localhost:9092` Java fallback (see issue
                # 2026-06-11-flink-stack-deploy-blockers, which is exactly the
                # outage this port-from-history is fixing).
                bootstrap_servers = os.environ.get("BOOTSTRAP_SERVERS", "")
                # get-bootstrap-brokers returns the brokers in no fixed order; a different order is a
                # property change that updates and restarts the app. Sort so synth is deterministic, as
                # fwe_lake_writer.py does (issue 2026-12-06-flink-bootstrap-servers-unsorted).
                bootstrap_servers = ",".join(
                    sorted(b.strip() for b in bootstrap_servers.split(",") if b.strip())
                )
                # If unset, render bootstrap.servers="" — Flink apps will
                # crash on the Java-code localhost:9092 fallback at startup
                # (TripProcessor.java:165 + EventDriven:90 throw on localhost
                # per issue 2026-06-11-flink-stack-deploy-blockers). Single
                # one-shot warning fires at FlinkStack construction time
                # (see __init__ above); no per-app print to keep deploy
                # output clean.
                # IAM auth ported from pre-fe42393 deployment/Makefile § configure-flink
                # (the per-app PropertyMap loop). The IAM permissions
                # (kafka-cluster:Connect/ReadData/WriteData/AlterGroup/etc.)
                # are already attached to flink_role above (see line ~219).
                #
                # Two distinct MSK auth surfaces in this codebase:
                #  - IoT Rule  → SCRAM (BootstrapBrokerStringSaslScram, port 9096)
                #                 wired in telemetry_integration_stack.py
                #  - Flink app → IAM   (BootstrapBrokerStringSaslIam,   port 9098)
                #                 wired here
                # Do NOT change the IoT Rule path — only Flink is IAM.
                #
                # group.id is intentionally NOT in this base block: every call
                # site overrides it per-app via additional_properties, matching
                # the pre-fe42393 configure-flink per-app GROUP_ID semantics
                # (each Flink app needs its own consumer group so they don't
                # compete for partitions on shared topics).
                base_properties.update({
                    "bootstrap.servers": bootstrap_servers,
                    "security.protocol": "SASL_SSL",
                    "sasl.mechanism": "AWS_MSK_IAM",
                    "sasl.jaas.config": "software.amazon.msk.auth.iam.IAMLoginModule required;",
                    "sasl.client.callback.handler.class": "software.amazon.msk.auth.iam.IAMClientCallbackHandler",
                    # Default input topic for apps that don't override
                    # (SimulatorPreprocessor, TelemetryEnhanced); FW overrides
                    # to fw-telemetry-raw, EventDriven uses KAFKA_TOPIC instead.
                    "input.topic": "cms-telemetry-raw",
                })
            
            if additional_properties:
                base_properties.update(additional_properties)
                
            # Typed ApplicationConfigurationProperty — PascalCase dict keys are silently
            # dropped by CDK's jsii layer. Typed objects fail loudly on unknown kwargs.
            # See docs/tech.md § (c.1) for the canonical pattern and spec
            # 2026-06-08-cms-flink-cfn-config-keys-fix for the root cause.
            # Do NOT add CloudWatch alarm authoring inline here — use standalone
            # aws_cloudwatch.Alarm constructs. See spec
            # 2026-06-08-cms-flink-cfn-config-keys-fix § Constraints (alarm-authoring
            # trap carry-forward).
            app_config = kinesisanalytics.CfnApplication.ApplicationConfigurationProperty(
                application_code_configuration=kinesisanalytics.CfnApplication.ApplicationCodeConfigurationProperty(
                    code_content=kinesisanalytics.CfnApplication.CodeContentProperty(
                        s3_content_location=kinesisanalytics.CfnApplication.S3ContentLocationProperty(
                            bucket_arn=self.jar_bucket.bucket_arn,
                            file_key=jar_s3_key,
                        ),
                    ),
                    code_content_type="ZIPFILE",
                ),
                flink_application_configuration=kinesisanalytics.CfnApplication.FlinkApplicationConfigurationProperty(
                    checkpoint_configuration=kinesisanalytics.CfnApplication.CheckpointConfigurationProperty(
                        configuration_type="CUSTOM",
                        checkpointing_enabled=True,
                        checkpoint_interval=60000,
                        min_pause_between_checkpoints=5000,
                    ),
                    # Do NOT add CloudWatch alarm authoring inline in monitoring_configuration
                    # — use standalone aws_cloudwatch.Alarm constructs (see existing alarms
                    # at the bottom of this stack). The dict-form silent-drop class
                    # (spec 2026-06-08-cms-flink-cfn-config-keys-fix § Constraints —
                    # alarm-authoring trap) means a future regression to PascalCase OR a
                    # nested alarm-config in monitoring_configuration would silently disable
                    # the alarm with no synth error.
                    monitoring_configuration=kinesisanalytics.CfnApplication.MonitoringConfigurationProperty(
                        configuration_type="CUSTOM",
                        metrics_level="APPLICATION",
                        log_level="INFO",
                    ),
                    parallelism_configuration=kinesisanalytics.CfnApplication.ParallelismConfigurationProperty(
                        # Must be CUSTOM because we supply explicit parallelism values.
                        # With DEFAULT, KDA rejects the UPDATE: "trying to provide custom
                        # values for the parallelism configuration ... update using
                        # ConfigurationTypeUpdate as CUSTOM" — which rolled back the whole
                        # flink stack (issues/2026-06-11-flink-stack-deploy-blockers).
                        configuration_type="CUSTOM",
                        parallelism=parallelism,
                        parallelism_per_kpu=1,
                        auto_scaling_enabled=True,
                    ),
                ),
                environment_properties=kinesisanalytics.CfnApplication.EnvironmentPropertiesProperty(
                    property_groups=[kinesisanalytics.CfnApplication.PropertyGroupProperty(
                        property_group_id="consumer.config.0",
                        property_map=base_properties,
                    )],
                ),
                vpc_configurations=(
                    [kinesisanalytics.CfnApplication.VpcConfigurationProperty(
                        subnet_ids=vpc_configuration_for_apps["SubnetIds"],
                        security_group_ids=vpc_configuration_for_apps["SecurityGroupIds"],
                    )]
                    if vpc_configuration_for_apps else None
                ),
            )

            # Add VPC configuration for MSK connectivity
            vpc_config = None
            if msk_available:
                if msk_stack:
                    # Use MSK stack subnets and security group
                    vpc_config = {
                        "SubnetIds": [subnet.subnet_id for subnet in subnets[:2]],
                        "SecurityGroupIds": [msk_security_group.security_group_id]
                    }
                elif hasattr(self, 'msk_vpc_id'):
                    # Use imported MSK VPC configuration
                    vpc_config = {
                        "SubnetIds": [
                            Fn.select(0, self.msk_subnet_ids),
                            Fn.select(1, self.msk_subnet_ids)
                        ],
                        "SecurityGroupIds": [self.msk_sg_id]
                    }

            return app_config
        
        # Custom resource to auto-start Flink applications
        flink_starter_role = iam.Role(
            self, "FlinkStarterRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AWSLambdaBasicExecutionRole")
            ],
            inline_policies={
                "FlinkAccess": iam.PolicyDocument(
                    statements=[
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=[
                                "kinesisanalytics:StartApplication",
                                "kinesisanalytics:DescribeApplication"
                            ],
                            resources=["*"]
                        )
                    ]
                )
            }
        )

        flink_starter_fn = lambda_.Function(
            self, "FlinkStarter",
            runtime=lambda_.Runtime.PYTHON_3_9,
            handler="index.lambda_handler",
            role=flink_starter_role,
            timeout=Duration.minutes(5),
            code=lambda_.Code.from_inline("""
import json
import boto3
import cfnresponse
import logging
import time

logger = logging.getLogger()
logger.setLevel(logging.INFO)

def lambda_handler(event, context):
    logger.info(f"Event: {json.dumps(event)}")
    
    try:
        request_type = event['RequestType']
        app_name = event['ResourceProperties']['ApplicationName']
        
        client = boto3.client('kinesisanalyticsv2')
        
        if request_type == 'Create':
            # Wait for application to be ready, then start it
            max_attempts = 30  # 5 minutes
            for attempt in range(max_attempts):
                try:
                    response = client.describe_application(ApplicationName=app_name)
                    status = response['ApplicationDetail']['ApplicationStatus']
                    
                    logger.info(f"Attempt {attempt + 1}: Application {app_name} status is {status}")
                    
                    if status == 'READY':
                        logger.info(f"Starting application {app_name}")
                        client.start_application(
                            ApplicationName=app_name,
                            RunConfiguration={
                                'ApplicationRestoreConfiguration': {
                                    'ApplicationRestoreType': 'SKIP_RESTORE_FROM_SNAPSHOT'
                                }
                            }
                        )
                        logger.info(f"Successfully started application {app_name}")
                        cfnresponse.send(event, context, cfnresponse.SUCCESS, {})
                        return
                    elif status == 'RUNNING':
                        logger.info(f"Application {app_name} is already running")
                        cfnresponse.send(event, context, cfnresponse.SUCCESS, {})
                        return
                    elif status in ['DELETING', 'STOPPING']:
                        raise Exception(f"Application {app_name} is in failed state: {status}")
                    
                    time.sleep(10)
                    
                except Exception as e:
                    if attempt == max_attempts - 1:
                        raise e
                    logger.warning(f"Attempt {attempt + 1} failed: {e}")
                    time.sleep(10)
            
            raise Exception(f"Timeout waiting for application {app_name} to be ready")
            
        else:
            # For Update/Delete, just return success
            cfnresponse.send(event, context, cfnresponse.SUCCESS, {})
            
    except Exception as e:
        logger.error(f"Error: {str(e)}", exc_info=True)
        cfnresponse.send(event, context, cfnresponse.FAILED, {}, str(e))
            """)
        )
        
        # Create VPC configuration for applications
        vpc_configuration = None
        if msk_vpc_id and msk_security_group_id and msk_subnet_ids:
            # Use hardcoded MSK VPC values
            vpc_configuration = {
                "SubnetIds": msk_subnet_ids[:2],  # Use first 2 subnets
                "SecurityGroupIds": [msk_security_group_id]
            }
        elif msk_stack:
            # Use MSK stack subnets and security group
            vpc_configuration = {
                "SubnetIds": [subnet.subnet_id for subnet in subnets[:2]],
                "SecurityGroupIds": [msk_security_group.security_group_id]
            }

        # 1. Event-Driven Telemetry Router (reads preprocessed, routes to domain topics)
        # EventDrivenTelemetryProcessor uses the same helper as the other 8 Flink
        # apps; auto.offset.reset='earliest' is the intentional override for
        # backfill-from-start semantics (spec 2026-06-08-cms-flink-cfn-config-keys-fix § Design item 2).
        #
        # FLEET_ENROLLMENT_TABLE / DEPLOYMENT_STAGE are passed to defeat
        # the "stage=prod" Java default at EventDrivenTelemetryProcessor.java:82
        # (`String stage = params.get("DEPLOYMENT_STAGE", "prod")`). Without
        # those keys, Java's enrollmentTable falls back to
        # `cms-prod-storage-fleet-enrollment` on every Flink app — a table
        # that doesn't exist outside the prod account → `Requested resource
        # not found` on every fleetId enrichment lookup. Same bug class as
        # 851addd (FW VEHICLES_TABLE) + a7d03f0 (Trip TRIPS_TABLE_NAME) —
        # historical configure-flink Makefile set FLEET_ENROLLMENT_TABLE
        # explicitly per-app (EXTRA_PROPS); fe42393's CDK migration dropped
        # it. Surfaced 2026-06-12 12:55 EDT during publish-gate validation.
        deployment_stage = construct_id.replace("-flink", "").split("-", 1)[-1]
        event_driven_app_config = create_flink_app_config("EventDrivenTelemetryProcessor", {
            "auto.offset.reset": "earliest",  # backfill from start; overrides helper default "latest"
            "KAFKA_TOPIC": "cms-telemetry-preprocessed",
            "group.id": f"{construct_id}-event-driven-telemetry-consumer",
            "TABLE_NAME": storage_tables['vehicles'].table_name,
            "DEPLOYMENT_STAGE": deployment_stage,
            "FLEET_ENROLLMENT_TABLE": storage_tables['fleet_enrollment'].table_name,
            # D6 / T8.1: live-path car-time guard window (seconds).
            # Signals with sample times older than this many seconds before IoT arrival
            # are excluded from the live Redis write.  Applies only to FWE records that
            # carry signalTimes.  Value from deployment/config/fwe_lake.yaml key
            # live_max_age_seconds.
            "live.max.age.seconds": _live_max_age_seconds,
        })

        self.event_driven_telemetry_processor = kinesisanalytics.CfnApplication(
            self, "EventDrivenTelemetryProcessor",
            application_name=f"{construct_id}-event-driven-telemetry-processor",
            runtime_environment="FLINK-1_18",
            service_execution_role=self.flink_role.role_arn,
            application_configuration=event_driven_app_config,
            application_description="Event-driven telemetry processor with MSK integration"
        )
        
        # Add CloudWatch logging to event-driven telemetry processor
        kinesisanalytics.CfnApplicationCloudWatchLoggingOption(
            self, "EventDrivenTelemetryLogging",
            application_name=self.event_driven_telemetry_processor.ref,
            cloud_watch_logging_option=kinesisanalytics.CfnApplicationCloudWatchLoggingOption.CloudWatchLoggingOptionProperty(
                log_stream_arn=f"arn:aws:logs:{self.region}:{self.account}:log-group:{self.event_driven_telemetry_log_group.log_group_name}:log-stream:kinesis-analytics-log-stream"
            )
        )
        
        # 1b. OEM Telemetry Processor (transforms OEM data to CMS format)
        oem_app_config = create_flink_app_config(
            "OEMTelemetryProcessor",
            {
                "group.id": "oem-telemetry-processor",
                "KAFKA_TOPIC": "cms-telemetry-oem",
                "S3_MANIFEST_BUCKET": f"cms-{construct_id.replace('-flink', '').split('-', 1)[-1]}-transform-manifests-{self.region}-{self.account}"
            }
        )
        
        self.oem_telemetry_processor = kinesisanalytics.CfnApplication(
            self, "OEMTelemetryProcessor",
            application_name=f"{construct_id}-oem-telemetry-processor",
            runtime_environment="FLINK-1_18",
            service_execution_role=self.flink_role.role_arn,
            application_configuration=oem_app_config,
            application_description="OEM telemetry transformer (OEM1/GM/Stellantis to CMS format)"
        )
        
        # Add CloudWatch logging to OEM telemetry processor
        kinesisanalytics.CfnApplicationCloudWatchLoggingOption(
            self, "OEMTelemetryLogging",
            application_name=self.oem_telemetry_processor.ref,
            cloud_watch_logging_option=kinesisanalytics.CfnApplicationCloudWatchLoggingOption.CloudWatchLoggingOptionProperty(
                log_stream_arn=f"arn:aws:logs:{self.region}:{self.account}:log-group:{self.oem_telemetry_log_group.log_group_name}:log-stream:kinesis-analytics-log-stream"
            )
        )
        
        # 1c. FW Telemetry Processor (decodes FleetWise protobuf -> cms-telemetry-preprocessed)
        self.fw_telemetry_processor = kinesisanalytics.CfnApplication(
            self, "FWTelemetryProcessor",
            application_name=f"{construct_id}-fw-telemetry-processor",
            runtime_environment="FLINK-1_18",
            service_execution_role=self.flink_role.role_arn,
            application_configuration=create_flink_app_config(
                "FWTelemetryProcessor",
                {
                    "group.id": "fw-telemetry-processor",
                    "input.topic": "fw-telemetry-raw",
                    "output.topic": "cms-telemetry-preprocessed",
                    # Java reads `TABLE_NAME` (FWTelemetryProcessor.java:121) — NOT
                    # `VEHICLES_TABLE`. The prior key name was silently ignored, so
                    # vehiclesTable would fall back to the cms-prod-* default on a
                    # CDK redeploy. Likewise DECODER_TABLE (read at :122) must be set
                    # or it defaults to cms-prod-decoder-manifest — which mislabels
                    # every signal via prod's divergent signal_id->FQN map and breaks
                    # trip creation. See issues/2026-06-11-fw-telemetry-decoder-table-prod-default.
                    "TABLE_NAME": storage_tables['vehicles'].table_name,
                    "DECODER_TABLE": f"{construct_id.replace('-flink', '')}-decoder-manifest",
                    # D6a: late-upload threshold (spec 2026-12-01-fwe-every-sample-stored D6a).
                    # FWTelemetryProcessor drops uploads older than this from
                    # cms-telemetry-preprocessed (trips/safety/maintenance never see old events).
                    # Value from deployment/config/fwe_lake.yaml key late_upload_threshold_seconds.
                    # Present whether or not the lake is deployed (the live-path guard is always on).
                    "late.upload.threshold.seconds": _late_upload_threshold_seconds,
                }
            ),
            application_description="FleetWise protobuf decoder (FWE binary -> CMS JSON)"
        )

        kinesisanalytics.CfnApplicationCloudWatchLoggingOption(
            self, "FWTelemetryLogging",
            application_name=self.fw_telemetry_processor.ref,
            cloud_watch_logging_option=kinesisanalytics.CfnApplicationCloudWatchLoggingOption.CloudWatchLoggingOptionProperty(
                log_stream_arn=f"arn:aws:logs:{self.region}:{self.account}:log-group:{self.fw_telemetry_log_group.log_group_name}:log-stream:kinesis-analytics-log-stream"
            )
        )

        # 1d. Simulator Preprocessor (decodes gzip+base64 from simulator -> cms-telemetry-preprocessed)
        self.simulator_preprocessor = kinesisanalytics.CfnApplication(
            self, "SimulatorPreprocessor",
            application_name=f"{construct_id}-simulator-preprocessor",
            runtime_environment="FLINK-1_18",
            service_execution_role=self.flink_role.role_arn,
            application_configuration=create_flink_app_config(
                "SimulatorPreprocessor",
                {
                    "group.id": "simulator-preprocessor",
                }
            ),
            application_description="Simulator preprocessor (gzip+base64 -> CMS JSON)"
        )

        kinesisanalytics.CfnApplicationCloudWatchLoggingOption(
            self, "SimulatorPreprocessorLogging",
            application_name=self.simulator_preprocessor.ref,
            cloud_watch_logging_option=kinesisanalytics.CfnApplicationCloudWatchLoggingOption.CloudWatchLoggingOptionProperty(
                log_stream_arn=f"arn:aws:logs:{self.region}:{self.account}:log-group:{self.simulator_preprocessor_log_group.log_group_name}:log-stream:kinesis-analytics-log-stream"
            )
        )

        # Cold-region race fix (2026-06-15): gate first KDA app on BucketDeployment JAR upload; rest of chain inherits transitively via line ~1019 serialize chain.
        self.simulator_preprocessor.node.add_dependency(self.node.find_child("FlinkJarDeployment"))

        # 2. Telemetry Enhanced Final Processor (matches cms-telemetry-enhanced-final)
        self.telemetry_enhanced_processor = kinesisanalytics.CfnApplication(
            self, "TelemetryEnhancedProcessor",
            application_name=f"{construct_id}-telemetry-enhanced-final",
            application_description="Enhanced telemetry processor with advanced analytics",
            runtime_environment="FLINK-1_18",
            service_execution_role=self.flink_role.role_arn,
            application_configuration=create_flink_app_config(
                "TelemetryDataProcessor",
                {
                    "group.id": "cms-enhanced-telemetry-processor-consumer",
                    "TABLE_NAME": storage_tables['telemetry'].table_name,
                    "TELEMETRY_TABLE_NAME": storage_tables['telemetry'].table_name,
                }
            )
        )
        
        # Add CloudWatch logging to telemetry enhanced processor
        kinesisanalytics.CfnApplicationCloudWatchLoggingOption(
            self, "TelemetryEnhancedLogging",
            application_name=self.telemetry_enhanced_processor.ref,
            cloud_watch_logging_option=kinesisanalytics.CfnApplicationCloudWatchLoggingOption.CloudWatchLoggingOptionProperty(
                log_stream_arn=f"arn:aws:logs:{self.region}:{self.account}:log-group:{self.telemetry_enhanced_log_group.log_group_name}:log-stream:kinesis-analytics-log-stream"
            )
        )
        
        # 3. Trip Processor (matches cms-trip-processor)
        self.trip_processor = kinesisanalytics.CfnApplication(
            self, "TripProcessor",
            application_name=f"{construct_id}-trip-processor", 
            application_description="Trip data processor with DynamoDB integration",
            runtime_environment="FLINK-1_18",
            service_execution_role=self.flink_role.role_arn,
            application_configuration=create_flink_app_config(
                "TripProcessor",
                {
                    "group.id": "trip-processor-consumer-fixed",
                    # Java reads `TABLE_NAME` (TripProcessor.java:154 —
                    # `applicationProperties.get("TABLE_NAME", "cms-dev-storage-trips")`).
                    # The prior `TRIPS_TABLE_NAME` key was silently ignored, so
                    # tripsTableName fell through to the hardcoded `cms-dev-storage-trips`
                    # default — which does not exist in staging/prod, producing
                    # `Requested resource not found (Service: DynamoDb)` on every
                    # `getActiveTripForVehicle` query (TripProcessor.java:688) and
                    # blocking ACTIVE-trip lookups stack-wide.
                    # Same bug class as 851addd fix(cdk) for FWTelemetryProcessor
                    # (VEHICLES_TABLE → TABLE_NAME) — Java is the source of truth
                    # for env-var keys.
                    "TABLE_NAME": storage_tables['trips'].table_name,
                },
                parallelism=3,
            )
        )
        
        # Add CloudWatch logging to trip processor
        kinesisanalytics.CfnApplicationCloudWatchLoggingOption(
            self, "TripProcessorLogging",
            application_name=self.trip_processor.ref,
            cloud_watch_logging_option=kinesisanalytics.CfnApplicationCloudWatchLoggingOption.CloudWatchLoggingOptionProperty(
                log_stream_arn=f"arn:aws:logs:{self.region}:{self.account}:log-group:{self.trip_log_group.log_group_name}:log-stream:kinesis-analytics-log-stream"
            )
        )
        
        # 4. Safety Processor (matches cms-safety-processor)
        # Derive stage from construct_id (e.g. cms-prod-flink -> prod)
        deployment_stage = construct_id.replace("-flink", "").split("-", 1)[-1]
        self.safety_processor = kinesisanalytics.CfnApplication(
            self, "SafetyProcessor",
            application_name=f"{construct_id}-safety-processor",
            application_description="Safety events processor with DynamoDB integration", 
            runtime_environment="FLINK-1_18",
            service_execution_role=self.flink_role.role_arn,
            application_configuration=create_flink_app_config(
                "SafetyProcessor",
                {
                    "group.id": "safety-processor-consumer",
                    "TABLE_NAME": storage_tables['safety_events'].table_name,
                    "safety.table.name": storage_tables['safety_events'].table_name,
                    "trips.table.name": storage_tables['trips'].table_name,
                    "event.catalog.table": f"cms-{deployment_stage}-event-catalog",
                    "signal.catalog.table": f"cms-{deployment_stage}-signal-catalog",
                }
            )
        )
        
        # Add CloudWatch logging to safety processor
        kinesisanalytics.CfnApplicationCloudWatchLoggingOption(
            self, "SafetyProcessorLogging",
            application_name=self.safety_processor.ref,
            cloud_watch_logging_option=kinesisanalytics.CfnApplicationCloudWatchLoggingOption.CloudWatchLoggingOptionProperty(
                log_stream_arn=f"arn:aws:logs:{self.region}:{self.account}:log-group:{self.safety_log_group.log_group_name}:log-stream:kinesis-analytics-log-stream"
            )
        )
        
        # 5. Maintenance Processor (matches cms-maintenance-processor-template)
        self.maintenance_processor = kinesisanalytics.CfnApplication(
            self, "MaintenanceProcessor",
            application_name=f"{construct_id}-maintenance-processor",
            application_description="Maintenance processor with UniversalProcessor entry point",
            runtime_environment="FLINK-1_18",
            service_execution_role=self.flink_role.role_arn,
            application_configuration=create_flink_app_config(
                "MaintenanceProcessor",
                {
                    "group.id": "cms-maintenance-processor-template-consumer",
                    "MAINTENANCE_TABLE_NAME": storage_tables['maintenance_events'].table_name,
                    "maintenance.table.name": storage_tables['maintenance_events'].table_name,
                    "trips.table.name": storage_tables['trips'].table_name,
                }
            )
        )
        
        # Add CloudWatch logging to maintenance processor
        kinesisanalytics.CfnApplicationCloudWatchLoggingOption(
            self, "MaintenanceProcessorLogging",
            application_name=self.maintenance_processor.ref,
            cloud_watch_logging_option=kinesisanalytics.CfnApplicationCloudWatchLoggingOption.CloudWatchLoggingOptionProperty(
                log_stream_arn=f"arn:aws:logs:{self.region}:{self.account}:log-group:{self.maintenance_log_group.log_group_name}:log-stream:kinesis-analytics-log-stream"
            )
        )
        
        # 6. Campaign Sync Processor - managed by fleetwise stack (not flink stack)

        # ── Serialize Flink app UPDATE/CREATE via DependsOn chain ──
        #
        # KDA's UpdateApplication API has a per-account-region control-plane
        # rate limit (~30-60 RPM, undocumented). When CFN issues UpdateApplication
        # for all 9 apps in parallel during a stack UPDATE, the bucket is
        # exhausted and several apps fail with:
        #   "Rate exceeded (Service: KinesisAnalyticsV2, Status Code: 400)
        #    HandlerErrorCode: GeneralServiceException"
        # after the SDK's 3 internal retries. The whole stack rolls back.
        # Repro: 2026-06-11 14:00 + 2026-06-12 09:46 + 2026-06-12 09:52 staging
        # deploys all hit this; see issues/2026-06-11-flink-stack-deploy-blockers
        # § "KDA UpdateApplication rate limit".
        #
        # Fix: chain DependsOn between every Flink app so CFN serializes the
        # UPDATE operations. Adds ~60s/app to deploy time (9 apps = ~9 min total
        # for the Flink portion) but makes deploys deterministic. Net cost is
        # acceptable for a reference template that customers deploy from the
        # public mirror — they would hit the same rate limit on first deploy
        # without this chain.
        #
        # Order is data-flow-aligned for readability (preprocessor → enhanced
        # processors → trip/safety/maintenance outputs) but the chain
        # is purely about serialization, not topological correctness.
        flink_app_chain = [
            self.simulator_preprocessor,
            self.event_driven_telemetry_processor,
            self.oem_telemetry_processor,
            self.fw_telemetry_processor,
            self.telemetry_enhanced_processor,
            self.trip_processor,
            self.safety_processor,
            self.maintenance_processor,
        ]
        for prev, curr in zip(flink_app_chain, flink_app_chain[1:]):
            curr.add_dependency(prev)

        # ── CloudWatch Alarms for Flink processor health ──
        from aws_cdk import aws_cloudwatch as cloudwatch

        # ── Spec 2026-06-17-oem1-event-driven-pipeline-scale: OEM1 path + domain-tier alarm tier ──
        # Standalone aws_cloudwatch.Alarm constructs per spec § Design 4 + Constraint 5.
        # SNS topic is account-region scoped — safe for cross-region deploys.
        from aws_cdk import aws_sns as sns
        from aws_cdk import aws_cloudwatch_actions as cw_actions
        from aws_cdk import aws_kms as kms

        # Encrypted with a customer-managed key that CloudWatch may use. CloudWatch
        # cannot publish to a topic on the AWS-managed alias/aws/sns key (its policy
        # can't grant cloudwatch.amazonaws.com), so with that key every Flink alarm
        # action failed and no alarm ever reached the subscriber (CMS issue
        # 2026-10-04-cms-flink-alarm-topic-cannot-deliver). Same shape as the
        # simulation stack's SimulationAlarmsKey, which delivers: account-conditioned
        # (confused-deputy prevention), rotation on.
        flink_alarms_key = kms.Key(
            self, "FlinkAlarmsKey",
            alias=f"alias/cms-{deployment_stage}-flink-alarms",
            description=(f"CMS {deployment_stage} Flink alarms topic encryption. Grants "
                         "CloudWatch the key use it needs to publish alarm notifications."),
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.DESTROY,
        )
        flink_alarms_key.add_to_resource_policy(iam.PolicyStatement(
            sid="AllowCloudWatchAlarms",
            principals=[iam.ServicePrincipal("cloudwatch.amazonaws.com")],
            actions=["kms:Decrypt", "kms:GenerateDataKey*"],
            resources=["*"],  # key policies scope to their own key
            conditions={"StringEquals": {"aws:SourceAccount": self.account}},
        ))
        flink_alarms_topic = sns.Topic(
            self, "FlinkAlarmsTopic",
            topic_name=f"cms-{deployment_stage}-flink-alarms",
            display_name=f"CMS {deployment_stage} Flink Alarms",
            master_key=flink_alarms_key,
        )

        # Optional email subscription — address supplied via FLINK_ALARM_EMAIL env var,
        # read in app.py and passed as flink_alarm_email kwarg. The literal address lives
        # in deployment/config/staging.env (publish-excluded) and must never appear in
        # this file, which ships to the public mirror.
        if flink_alarm_email:
            from aws_cdk import aws_sns_subscriptions as sns_subscriptions
            flink_alarms_topic.add_subscription(
                sns_subscriptions.EmailSubscription(flink_alarm_email)
            )

        # Exported for the OEM1 connector stack's alarms (prompt 451), which import it rather than
        # build the ARN from the name: a missing Flink stack then fails the connector deploy instead of
        # leaving its alarms pointing at a topic that doesn't exist.
        CfnOutput(
            self, "FlinkAlarmsTopicArn",
            value=flink_alarms_topic.topic_arn,
            export_name=flink_alarms_topic_export(deployment_stage),
        )

        critical_apps = [
            ("fw-telemetry-processor", self.fw_telemetry_processor),
            ("trip-processor", self.trip_processor),
            ("safety-processor", self.safety_processor),
            ("simulator-preprocessor", self.simulator_preprocessor),
            ("event-driven-telemetry-processor", self.event_driven_telemetry_processor),
            ("maintenance-processor", self.maintenance_processor),
        ]

        for short_name, app_resource in critical_apps:
            full_name = f"{construct_id}-{short_name}"
            # Downtime alarm - fires if app has >1 min downtime in 5 min window. It notifies the
            # Flink alarms topic: before prompt 451 these six alarms had no action, so a failing
            # fw-telemetry processor or simulator preprocessor (no -down-new alarm) emailed nobody
            # (issue 2026-12-19-flink-alarms-notify-nobody).
            legacy_down = cloudwatch.Alarm(
                self, f"Alarm-{short_name}-down",
                alarm_name=f"{full_name}-down",
                alarm_description=f"Flink app {short_name} has been down for >1 min",
                metric=cloudwatch.Metric(
                    namespace="AWS/KinesisAnalytics",
                    metric_name="downtime",
                    dimensions_map={"Application": full_name},
                    statistic="Maximum",
                    period=Duration.minutes(5),
                ),
                threshold=60000,
                evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            legacy_down.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

        # Idle processing alarms for data-path processors
        for short_name in ["fw-telemetry-processor", "trip-processor"]:
            full_name = f"{construct_id}-{short_name}"
            legacy_idle = cloudwatch.Alarm(
                self, f"Alarm-{short_name}-idle",
                alarm_name=f"{full_name}-idle",
                alarm_description=f"Flink app {short_name} processed 0 records in 10 min",
                metric=cloudwatch.Metric(
                    namespace="AWS/KinesisAnalytics",
                    metric_name="numRecordsInPerSecond",
                    dimensions_map={"Application": full_name},
                    statistic="Sum",
                    period=Duration.minutes(10),
                ),
                threshold=0,
                evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
            )
            legacy_idle.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

        # Six domain-tier + OEM1-path processors to monitor
        domain_tier_apps = [
            ("oem-telemetry", f"{construct_id}-oem-telemetry-processor"),
            ("event-driven", f"{construct_id}-event-driven-telemetry-processor"),
            ("trip", f"{construct_id}-trip-processor"),
            ("safety", f"{construct_id}-safety-processor"),
            ("maintenance", f"{construct_id}-maintenance-processor"),
            ("telemetry-data", f"{construct_id}-telemetry-enhanced-final"),
        ]

        for short_key, app_full_name in domain_tier_apps:
            # records_lag_max > 10000 for 3 consecutive 5-min periods
            lag_alarm = cloudwatch.Alarm(
                self, f"FlinkAlarm-{short_key}-lag",
                alarm_name=f"{app_full_name}-lag-high",
                alarm_description=f"{short_key}: records_lag_max sustained >10k — consumer falling behind",
                metric=cloudwatch.Metric(
                    namespace="AWS/KinesisAnalytics",
                    metric_name="records_lag_max",
                    dimensions_map={"Application": app_full_name},
                    statistic="Maximum",
                    period=Duration.minutes(5),
                ),
                threshold=10000,
                evaluation_periods=3,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            lag_alarm.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

            # downtime > 0 for 1×1min
            down_alarm = cloudwatch.Alarm(
                self, f"FlinkAlarm-{short_key}-down",
                alarm_name=f"{app_full_name}-down-new",
                alarm_description=f"{short_key}: downtime > 0 — app not running",
                metric=cloudwatch.Metric(
                    namespace="AWS/KinesisAnalytics",
                    metric_name="downtime",
                    dimensions_map={"Application": app_full_name},
                    statistic="Maximum",
                    period=Duration.minutes(1),
                ),
                threshold=0,
                evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            down_alarm.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

            # fullRestarts > 2 in 15min (3 periods of 5min)
            restart_alarm = cloudwatch.Alarm(
                self, f"FlinkAlarm-{short_key}-restarts",
                alarm_name=f"{app_full_name}-restarts",
                alarm_description=f"{short_key}: fullRestarts > 2 in 15min — crash loop",
                metric=cloudwatch.Metric(
                    namespace="AWS/KinesisAnalytics",
                    metric_name="fullRestarts",
                    dimensions_map={"Application": app_full_name},
                    statistic="Sum",
                    period=Duration.minutes(5),
                ),
                threshold=2,
                evaluation_periods=3,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            restart_alarm.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

            # A NEW failed checkpoint in the last 5 min. numberOfFailedCheckpoints is a
            # running total since the job started, so "> 0" latched in ALARM after the
            # first failure until the app restarted and hid every later one (2026-10-04
            # 23:27Z: one failure per app, six alarms stuck). DIFF of the 5-minute Maximum
            # is the increase since the previous period. A restart resets the total: the
            # step is negative, and then the new total itself is the increase (a failure
            # right after a restart would otherwise read as a negative DIFF). Two
            # evaluation periods so the expression always has the previous datapoint it
            # needs; one breaching datapoint is enough.
            checkpoint_alarm = cloudwatch.Alarm(
                self, f"FlinkAlarm-{short_key}-failed-checkpoints",
                alarm_name=f"{app_full_name}-failed-checkpoints",
                alarm_description=(f"{short_key}: numberOfFailedCheckpoints increased in the last "
                                   "5 min — state/sink health issue"),
                metric=cloudwatch.MathExpression(
                    expression="IF(DIFF(m1) < 0, m1, DIFF(m1))",
                    using_metrics={"m1": cloudwatch.Metric(
                        namespace="AWS/KinesisAnalytics",
                        metric_name="numberOfFailedCheckpoints",
                        dimensions_map={"Application": app_full_name},
                        statistic="Maximum",
                        period=Duration.minutes(5),
                    )},
                    period=Duration.minutes(5),
                    label="New failed checkpoints",
                ),
                threshold=0,
                evaluation_periods=2,
                datapoints_to_alarm=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            checkpoint_alarm.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

            # containerCPUUtilization > 75% for 3×5min
            cpu_alarm = cloudwatch.Alarm(
                self, f"FlinkAlarm-{short_key}-cpu",
                alarm_name=f"{app_full_name}-cpu-high",
                alarm_description=f"{short_key}: containerCPUUtilization > 75% — capacity planning signal",
                metric=cloudwatch.Metric(
                    namespace="AWS/KinesisAnalytics",
                    metric_name="containerCPUUtilization",
                    dimensions_map={"Application": app_full_name},
                    statistic="Maximum",
                    period=Duration.minutes(5),
                ),
                threshold=75,
                evaluation_periods=3,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            cpu_alarm.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

        # ── FG4.1: D5 unmatched-topic alarm ─────────────────────────────────────────────
        # Fires when the kinesisanalytics/UnmatchedTopicRecordsTotal counter increases: a
        # pattern-matched topic has no manifest and its records are dropped.
        #
        # UnmatchedTopicRecordsTotal is a running total since the job started, and Managed Flink
        # republishes it (at 0 too) every reporting interval. Same shape as the failed-checkpoints
        # and unknown-campaign alarms: m1 is the 5-minute Maximum (the total at that point), and
        # the alarm reads the increase since the previous period; after a restart (negative step)
        # the new total. With 2 evaluation periods and 1 to alarm it returns to OK two periods
        # (10-15 minutes) after the last unmatched record.
        # It was RATE() over the 5-minute Sum: the Sum of a republished total depends on how
        # many times it was published in the period, so RATE of it stayed above 0 with no new
        # records and the alarm latched (issue 2026-09-14-d5-unmatched-topic-alarm-does-not-self-clear).
        #
        # treat_missing_data=NOT_BREACHING: no datapoints (app stopped) is not an unmatched topic.
        oem_app_full_name = f"{construct_id}-oem-telemetry-processor"
        unmatched_topic_metric = cloudwatch.Metric(
            namespace="AWS/KinesisAnalytics",
            metric_name="UnmatchedTopicRecordsTotal",
            dimensions_map={"Application": oem_app_full_name},
            statistic="Maximum",
            period=Duration.minutes(5),
        )
        unmatched_topic_alarm = cloudwatch.Alarm(
            self, "FlinkAlarm-oem-telemetry-unmatched-topic",
            alarm_name=f"{oem_app_full_name}-unmatched-topic",
            alarm_description=(
                "oem-telemetry: UnmatchedTopicRecordsTotal increased in the last 5 min: a pattern-matched topic "
                "has no manifest; records are being dropped (D5 / spec 2026-09-12-cs-simulator-oem2-manifest-path). "
                "The app log names the topic ('D5: unmatched topic ...')"
            ),
            metric=cloudwatch.MathExpression(
                expression="IF(DIFF(m1) < 0, m1, DIFF(m1))",
                using_metrics={"m1": unmatched_topic_metric},
                period=Duration.minutes(5),
                label="Unmatched-topic records dropped",
            ),
            threshold=0,
            evaluation_periods=2,
            datapoints_to_alarm=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        unmatched_topic_alarm.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

        # Frames of a campaign whose name gets no telemetry-table row. TelemetryDataProcessor
        # keeps a FleetWise frame only for listed campaign names, and an unlisted name used to
        # lose every row silently: the live tier's campaign, for 10 days (issues
        # 2026-11-07-live-tier-fwe-telemetry-rows-dropped, 2026-11-08-flink-unknown-campaign-
        # drops-silent). The app counts such frames in kinesisanalytics/UnknownCampaignFramesDropped,
        # a running total since the job started that Managed Flink publishes at 0 too. Same shape
        # as the failed-checkpoints alarms above: the increase since the previous 5-minute
        # Maximum, and after a restart (negative step) the new total. It stays in ALARM while
        # frames keep being dropped; the app log names the campaign.
        telemetry_app_full_name = f"{construct_id}-telemetry-enhanced-final"
        unknown_campaign_alarm = cloudwatch.Alarm(
            self, "FlinkAlarm-telemetry-data-unknown-campaign",
            alarm_name=f"{telemetry_app_full_name}-unknown-campaign-dropped",
            alarm_description=(
                "telemetry-data: frames of an unknown campaign (no telemetry-table prefix, not a "
                "safety or UDS campaign) were dropped from the telemetry table in the last 5 min. The "
                "app log names it "
                "('Unknown campaign ...'); add its prefix to TELEMETRY_TABLE_CAMPAIGN_PREFIXES or "
                "rename the campaign (modules/flink/README.md)"
            ),
            metric=cloudwatch.MathExpression(
                expression="IF(DIFF(m1) < 0, m1, DIFF(m1))",
                using_metrics={"m1": cloudwatch.Metric(
                    namespace="AWS/KinesisAnalytics",
                    metric_name="UnknownCampaignFramesDropped",
                    dimensions_map={"Application": telemetry_app_full_name},
                    statistic="Maximum",
                    period=Duration.minutes(5),
                )},
                period=Duration.minutes(5),
                label="Unknown-campaign frames dropped",
            ),
            threshold=0,
            evaluation_periods=2,
            datapoints_to_alarm=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        unknown_campaign_alarm.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

        # Alarm when the event-driven processor fails to load the signal catalog.
        # SignalCatalogLoader logs "Failed to load signal catalog" on each failed load
        # (first load or reload every 60 s). If no catalog has loaded,
        # EventDrivenTelemetryProcessor decodes nothing — live state goes stale — with no
        # page to an operator. Shape: fwe_telemetry_stack.py:584-622.
        # issue: 2026-12-08-signal-catalog-load-failure-no-alarm
        signal_catalog_load_failed_filter = logs.MetricFilter(
            self, "SignalCatalogLoadFailedFilter",
            log_group=self.event_driven_telemetry_log_group,
            filter_pattern=logs.FilterPattern.literal('"Failed to load signal catalog"'),
            metric_namespace="CMS/Flink",
            metric_name=f"{construct_id}-event-driven-telemetry-processor-signal-catalog-load-failures",
            metric_value="1",
            default_value=0,
        )
        signal_catalog_load_failed_alarm = cloudwatch.Alarm(
            self, "FlinkAlarm-event-driven-signal-catalog-load-failed",
            alarm_name=f"{construct_id}-event-driven-telemetry-processor-signal-catalog-load-failed",
            alarm_description=(
                f"event-driven-telemetry-processor could not load cms-{deployment_stage}-signal-catalog; "
                "if no catalog has loaded, no telemetry is decoded (live state goes stale); "
                "the app log line starts 'Failed to load signal catalog'. It also fires on a failed reload "
                "that keeps the last good load (decoding continues), and on the processor's drop-sample "
                "warning, which quotes the same phrase"
            ),
            metric=cloudwatch.Metric(
                namespace="CMS/Flink",
                metric_name=f"{construct_id}-event-driven-telemetry-processor-signal-catalog-load-failures",
                statistic="Sum",
                period=Duration.minutes(5),
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        signal_catalog_load_failed_alarm.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

        # ── T3.3: Critical Event Engine ───────────────────────────────────────────
        # Own IAM role (S4 — no managed policies; exact action sets; MSK scoped to
        # one topic and one group). App with snapshotting on, parallelism=1,
        # autoscaling off. Alarms on the existing flink_alarms_topic.
        _ce_app_name = f"{construct_id}-critical-event-engine"
        _ce_episodes_table = f"cms-{deployment_stage}-critical-events"
        _ce_rules_table    = f"cms-{deployment_stage}-critical-event-rules"
        _ce_signal_catalog = f"cms-{deployment_stage}-signal-catalog"
        # Stage 2 lookup tables (T3.3). Defined in data_processing_stack.py (model-manifest)
        # and storage_stack.py (storage-geofences, storage-fleet-locations); ARNs built from
        # names like the tables above, so no cross-stack export.
        _ce_model_manifest   = f"cms-{deployment_stage}-model-manifest"
        _ce_geofences        = f"cms-{deployment_stage}-storage-geofences"
        _ce_fleet_locations  = f"cms-{deployment_stage}-storage-fleet-locations"

        _ce_episodes_arn = Fn.sub(
            "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
            + _ce_episodes_table
        )
        _ce_rules_arn = Fn.sub(
            "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
            + _ce_rules_table
        )
        _ce_signal_catalog_arn = Fn.sub(
            "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
            + _ce_signal_catalog
        )
        _ce_ddb_table_prefix = "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
        _ce_model_manifest_arn = Fn.sub(_ce_ddb_table_prefix + _ce_model_manifest)
        _ce_geofences_index_arn = Fn.sub(_ce_ddb_table_prefix + _ce_geofences + "/index/vehicleId-index")
        _ce_geofences_arn = Fn.sub(_ce_ddb_table_prefix + _ce_geofences)
        _ce_fleet_locations_arn = Fn.sub(_ce_ddb_table_prefix + _ce_fleet_locations)

        self.critical_event_engine_role = iam.Role(
            self, "CriticalEventEngineRole",
            role_name=Fn.sub(
                f"cms-{deployment_stage}-critical-event-engine-${{AWS::Region}}"
            ),
            assumed_by=iam.ServicePrincipal("kinesisanalytics.amazonaws.com"),
            # S4: no managed policies
        )
        self.critical_event_engine_role.add_to_policy(iam.PolicyStatement(
            sid="CeEpisodesWrite",
            actions=["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:GetItem",
                     "dynamodb:Query", "dynamodb:ConditionCheckItem"],
            resources=[_ce_episodes_arn],
        ))
        self.critical_event_engine_role.add_to_policy(iam.PolicyStatement(
            sid="CeRulesAndCatalogScan",
            actions=["dynamodb:Scan"],
            resources=[_ce_rules_arn, _ce_signal_catalog_arn],
        ))
        self.critical_event_engine_role.add_to_policy(iam.PolicyStatement(
            sid="CeVehiclesFuelType",
            actions=["dynamodb:GetItem"],
            resources=[storage_tables['vehicles'].table_arn],
        ))
        # Stage 2 reads (T3.3), exactly the calls the job makes:
        # PowertrainLookup GetItem on the model manifest; KnownPlaceLookup Query on
        # geofences' vehicleId-index only (it never queries the base table; filter active) and
        # Query on fleet-locations (PK fleetId).
        # The fleetId / modelManifestName reads on the vehicles table are GetItem with a
        # projection, already covered by CeVehiclesFuelType (GetItem is item-level). So is the
        # geofencing T4.1c FleetTypeLookup (GetItem projecting attributes.fleetType, D8 addressee).
        # All three tables use AWS-managed or AWS-owned encryption, so no kms:Decrypt.
        self.critical_event_engine_role.add_to_policy(iam.PolicyStatement(
            sid="CeModelManifestRead",
            actions=["dynamodb:GetItem"],
            resources=[_ce_model_manifest_arn],
        ))
        self.critical_event_engine_role.add_to_policy(iam.PolicyStatement(
            sid="CeGeofencesQuery",
            actions=["dynamodb:Query"],
            resources=[_ce_geofences_index_arn],
        ))
        # Geofencing D5 / decision 28: FenceSource scans the geofences BASE table (every 60 s) to
        # load active schema 2 fences. Scan only, on the exact base table ARN: not /index/*, not a
        # table glob, and no write (S15: only the commands role writes fences).
        self.critical_event_engine_role.add_to_policy(iam.PolicyStatement(
            sid="CeGeofencesScan",
            actions=["dynamodb:Scan"],
            resources=[_ce_geofences_arn],
        ))
        self.critical_event_engine_role.add_to_policy(iam.PolicyStatement(
            sid="CeFleetLocationsQuery",
            actions=["dynamodb:Query"],
            resources=[_ce_fleet_locations_arn],
        ))
        # Logs: scoped to this app's log group only (not /aws/kinesis-analytics/*)
        _ce_log_group_name = self.critical_event_engine_log_group.log_group_name
        self.critical_event_engine_role.add_to_policy(iam.PolicyStatement(
            sid="CeLogs",
            actions=["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents",
                     "logs:DescribeLogGroups", "logs:DescribeLogStreams"],
            # log_group_arn is GetAtt Arn, which ends in ":*". Fn.sub over a string holding the log group's name
            # token rendered Fn::Sub with a Fn::Join argument, which CloudFormation rejects (prompt 97).
            resources=[self.critical_event_engine_log_group.log_group_arn],
        ))
        # S3: JAR object only. s3:GetObjectVersion lets the deploy pin the app to one JAR
        # object version (UpdateApplication ObjectVersionUpdate, deploy-flink-fast step 3) like
        # the other apps; without it KDA refuses the pin and the engine loads whatever version
        # was uploaded last (issue 2026-12-11-protobuf-java-cve-2024-7254, backlog CE engine JAR pin).
        self.critical_event_engine_role.add_to_policy(iam.PolicyStatement(
            sid="CeJarRead",
            actions=["s3:GetObject", "s3:GetObjectVersion"],
            # The pinned key (spec 2026-12-21-flink-code-pins), so a pin to another jars/ key is readable.
            resources=[f"{self.jar_bucket.bucket_arn}/"
                       f"{flink_code_pins.location(code_pins, _ce_app_name, flink_code_pins.SHARED_JAR_KEY)[0]}"],
        ))
        # VPC ENI — same resource (*) as the shared flink_role (S4 note: resource is *)
        self.critical_event_engine_role.add_to_policy(iam.PolicyStatement(
            sid="CeVpcEni",
            actions=["ec2:CreateNetworkInterface", "ec2:DeleteNetworkInterface",
                     "ec2:DescribeNetworkInterfaces", "ec2:DescribeVpcs",
                     "ec2:DescribeSubnets", "ec2:DescribeSecurityGroups",
                     "ec2:DescribeDhcpOptions", "ec2:CreateNetworkInterfacePermission",
                     "ec2:AttachNetworkInterface", "ec2:DetachNetworkInterface"],
            resources=["*"],
        ))
        # MSK: cluster Connect + topic (DescribeTopic, ReadData) + group (DescribeGroup, AlterGroup)
        if msk_available:
            try:
                _ce_cluster_arn = Fn.import_value(
                    f"cms-{construct_id.split('-')[1]}-msk-cluster-arn"
                )
                _ce_name_uuid = Fn.select(1, Fn.split(":cluster/", _ce_cluster_arn))
                _ce_topic_arn = Fn.join("", [
                    f"arn:aws:kafka:{self.region}:{self.account}:topic/",
                    _ce_name_uuid, "/cms-telemetry-preprocessed",
                ])
                _ce_group_arn = Fn.join("", [
                    f"arn:aws:kafka:{self.region}:{self.account}:group/",
                    _ce_name_uuid, "/critical-event-engine-group",
                ])
                self.critical_event_engine_role.add_to_policy(iam.PolicyStatement(
                    sid="CeMskConnect",
                    actions=["kafka-cluster:Connect"],
                    resources=[_ce_cluster_arn],
                ))
                self.critical_event_engine_role.add_to_policy(iam.PolicyStatement(
                    sid="CeMskTopic",
                    actions=["kafka-cluster:DescribeTopic", "kafka-cluster:ReadData"],
                    resources=[_ce_topic_arn],
                ))
                self.critical_event_engine_role.add_to_policy(iam.PolicyStatement(
                    sid="CeMskGroup",
                    actions=["kafka-cluster:DescribeGroup", "kafka-cluster:AlterGroup"],
                    resources=[_ce_group_arn],
                ))
            except Exception as e:
                print(f"Could not build CE engine MSK ARNs: {e}")

        # Critical-event-engine Flink app (D1):
        # parallelism=1, autoscaling=off, snapshotting=on, same JAR + VPC as other apps.
        _ce_bootstrap_servers = ""
        if msk_available:
            _ce_bootstrap_servers = ",".join(
                sorted(b.strip() for b in
                       os.environ.get("BOOTSTRAP_SERVERS", "").split(",") if b.strip())
            )
        _ce_props = {
            "PROCESSOR_TYPE": "CriticalEventEngine",
            "auto.offset.reset": "latest",
            "enable.auto.commit": "false",
            "aws.region": self.region,
            "REDIS_ENDPOINT": (msk_stack.redis_endpoint if msk_stack
                               else os.environ.get("REDIS_ENDPOINT", "")),
            "input.topic": "cms-telemetry-preprocessed",
            "group.id": "critical-event-engine-group",
            "EPISODES_TABLE": _ce_episodes_table,
            "RULES_TABLE": _ce_rules_table,
            "SIGNAL_CATALOG_TABLE": _ce_signal_catalog,
            "DEPLOYMENT_STAGE": deployment_stage,
            "TABLE_NAME": storage_tables['vehicles'].table_name,
            "MODEL_MANIFEST_TABLE": _ce_model_manifest,
            "GEOFENCES_TABLE": _ce_geofences,
            "FLEET_LOCATIONS_TABLE": _ce_fleet_locations,
        }
        if msk_available:
            _ce_props.update({
                "bootstrap.servers": _ce_bootstrap_servers,
                "security.protocol": "SASL_SSL",
                "sasl.mechanism": "AWS_MSK_IAM",
                "sasl.jaas.config": "software.amazon.msk.auth.iam.IAMLoginModule required;",
                "sasl.client.callback.handler.class":
                    "software.amazon.msk.auth.iam.IAMClientCallbackHandler",
            })

        _ce_jar_s3_key = "jars/cms-telemetry-processor-1.0.0.zip"
        self.critical_event_engine = kinesisanalytics.CfnApplication(
            self, "CriticalEventEngine",
            application_name=_ce_app_name,
            runtime_environment="FLINK-1_18",
            service_execution_role=self.critical_event_engine_role.role_arn,
            application_configuration=kinesisanalytics.CfnApplication.ApplicationConfigurationProperty(
                application_code_configuration=kinesisanalytics.CfnApplication.ApplicationCodeConfigurationProperty(
                    code_content=kinesisanalytics.CfnApplication.CodeContentProperty(
                        s3_content_location=kinesisanalytics.CfnApplication.S3ContentLocationProperty(
                            bucket_arn=self.jar_bucket.bucket_arn,
                            file_key=_ce_jar_s3_key,
                        ),
                    ),
                    code_content_type="ZIPFILE",
                ),
                flink_application_configuration=kinesisanalytics.CfnApplication.FlinkApplicationConfigurationProperty(
                    checkpoint_configuration=kinesisanalytics.CfnApplication.CheckpointConfigurationProperty(
                        configuration_type="CUSTOM",
                        checkpointing_enabled=True,
                        checkpoint_interval=60000,
                        min_pause_between_checkpoints=5000,
                    ),
                    monitoring_configuration=kinesisanalytics.CfnApplication.MonitoringConfigurationProperty(
                        configuration_type="CUSTOM",
                        metrics_level="APPLICATION",
                        log_level="INFO",
                    ),
                    parallelism_configuration=kinesisanalytics.CfnApplication.ParallelismConfigurationProperty(
                        configuration_type="CUSTOM",
                        parallelism=1,
                        parallelism_per_kpu=1,
                        auto_scaling_enabled=False,
                    ),
                ),
                environment_properties=kinesisanalytics.CfnApplication.EnvironmentPropertiesProperty(
                    property_groups=[kinesisanalytics.CfnApplication.PropertyGroupProperty(
                        property_group_id="consumer.config.0",
                        property_map=_ce_props,
                    )],
                ),
                application_snapshot_configuration=kinesisanalytics.CfnApplication.ApplicationSnapshotConfigurationProperty(
                    snapshots_enabled=True,
                ),
                vpc_configurations=(
                    [kinesisanalytics.CfnApplication.VpcConfigurationProperty(
                        subnet_ids=vpc_configuration_for_apps["SubnetIds"],
                        security_group_ids=vpc_configuration_for_apps["SecurityGroupIds"],
                    )]
                    if vpc_configuration_for_apps else None
                ),
            ),
            application_description="Critical-event engine (RSA-grade driver alerts)",
        )
        # CreateApplication checks the role can read the JAR, so the app must wait for the
        # role's DefaultPolicy (s3:GetObject) and for the JAR upload. Without these edges
        # CloudFormation created the app in parallel with the policy and the 2026-12-10 staging
        # deploy rolled back ("We are unable to get the specified fileKey", issue
        # 2026-12-10-ce-engine-app-races-its-role-policy). Same JAR edge as simulator_preprocessor.
        _ce_default_policy = self.critical_event_engine_role.node.find_child("DefaultPolicy")
        self.critical_event_engine.node.add_dependency(_ce_default_policy)
        self.critical_event_engine.node.add_dependency(self.node.find_child("FlinkJarDeployment"))

        kinesisanalytics.CfnApplicationCloudWatchLoggingOption(
            self, "CriticalEventEngineLogging",
            application_name=self.critical_event_engine.ref,
            cloud_watch_logging_option=kinesisanalytics.CfnApplicationCloudWatchLoggingOption.CloudWatchLoggingOptionProperty(
                log_stream_arn=(
                    f"arn:aws:logs:{self.region}:{self.account}:log-group:"
                    f"{_ce_log_group_name}:log-stream:kinesis-analytics-log-stream"
                )
            ),
        )

        # Alarms for the critical-event-engine on the existing Flink alarms topic.
        # (1) Failed checkpoints — same DIFF-based expression as domain-tier apps.
        #     Name uses "-chkpt-failed" to avoid being counted by the
        #     test_six_failed_checkpoint_alarms assertion (which counts exactly 6).
        _ce_app_full = _ce_app_name
        ce_checkpoint_alarm = cloudwatch.Alarm(
            self, "FlinkAlarm-critical-event-engine-chkpt-failed",
            alarm_name=f"{_ce_app_full}-chkpt-failed",
            alarm_description=(
                "critical-event-engine: numberOfFailedCheckpoints increased — "
                "state/sink health issue"
            ),
            metric=cloudwatch.MathExpression(
                expression="IF(DIFF(m1) < 0, m1, DIFF(m1))",
                using_metrics={"m1": cloudwatch.Metric(
                    namespace="AWS/KinesisAnalytics",
                    metric_name="numberOfFailedCheckpoints",
                    dimensions_map={"Application": _ce_app_full},
                    statistic="Maximum",
                    period=Duration.minutes(5),
                )},
                period=Duration.minutes(5),
                label="New failed checkpoints",
            ),
            threshold=0,
            evaluation_periods=2,
            datapoints_to_alarm=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        ce_checkpoint_alarm.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

        # (2) CriticalEventWriteFailures — episode store write failure counter
        #     (EpisodeStore.java counts this when retries are exhausted, D5).
        #     Same DIFF-based expression: a running total, alarm on any increase.
        ce_write_alarm = cloudwatch.Alarm(
            self, "FlinkAlarm-critical-event-engine-write-failures",
            alarm_name=f"{_ce_app_full}-write-failures",
            alarm_description=(
                "critical-event-engine: CriticalEventWriteFailures counter increased — "
                "DynamoDB episode write failing after retries"
            ),
            metric=cloudwatch.MathExpression(
                expression="IF(DIFF(m1) < 0, m1, DIFF(m1))",
                using_metrics={"m1": cloudwatch.Metric(
                    namespace="AWS/KinesisAnalytics",
                    metric_name="CriticalEventWriteFailures",
                    dimensions_map={"Application": _ce_app_full},
                    statistic="Maximum",
                    period=Duration.minutes(5),
                )},
                period=Duration.minutes(5),
                label="CriticalEventWriteFailures increase",
            ),
            threshold=0,
            evaluation_periods=2,
            datapoints_to_alarm=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        ce_write_alarm.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

        # (2b) EventRulesRefused — a refused row silently stops that event's P0 while the other rules keep the
        #      rules-loaded gauge above 0 (security review g3 S3). Same DIFF shape as write-failures.
        ce_refused_alarm = cloudwatch.Alarm(
            self, "FlinkAlarm-critical-event-engine-rules-refused",
            alarm_name=f"{_ce_app_full}-rules-refused",
            alarm_description=(
                "critical-event-engine: EventRulesRefused counter increased — a rule row failed validation "
                "at load and its event will not alert (engine log has the event_id and error code)"
            ),
            metric=cloudwatch.MathExpression(
                expression="IF(DIFF(m1) < 0, m1, DIFF(m1))",
                using_metrics={"m1": cloudwatch.Metric(
                    namespace="AWS/KinesisAnalytics",
                    metric_name="EventRulesRefused",
                    dimensions_map={"Application": _ce_app_full},
                    statistic="Maximum",
                    period=Duration.minutes(5),
                )},
                period=Duration.minutes(5),
                label="EventRulesRefused increase",
            ),
            threshold=0,
            evaluation_periods=2,
            datapoints_to_alarm=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        ce_refused_alarm.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

        # (3) CriticalEventRulesLoaded — gauge (not a counter), alarm when < 1.
        #     The Java helper registers this under the kinesisanalytics group (C2).
        #     Minimum over 2×5 min; NOT_BREACHING on missing data (app stopped is not an alert).
        ce_rules_loaded_alarm = cloudwatch.Alarm(
            self, "FlinkAlarm-critical-event-engine-rules-loaded",
            alarm_name=f"{_ce_app_full}-rules-loaded",
            alarm_description=(
                "critical-event-engine: CriticalEventRulesLoaded gauge < 1 — "
                "engine running with zero rules; no P0 alerts will fire"
            ),
            metric=cloudwatch.Metric(
                namespace="AWS/KinesisAnalytics",
                metric_name="CriticalEventRulesLoaded",
                dimensions_map={"Application": _ce_app_full},
                statistic="Minimum",
                period=Duration.minutes(5),
            ),
            threshold=1,
            evaluation_periods=2,
            datapoints_to_alarm=2,
            comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        ce_rules_loaded_alarm.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

        # (4) Downtime (prompt 451). Same metric and threshold as the domain-tier -down-new alarms,
        #     but missing data is BREACHING over 5 of 5 one-minute periods: a cleanly stopped app
        #     publishes no metrics, so a notBreaching downtime alarm never fires for it, and this app
        #     is the P0 alert path. A deploy stop longer than 5 min emails once.
        ce_down_alarm = cloudwatch.Alarm(
            self, "FlinkAlarm-critical-event-engine-down",
            alarm_name=f"{_ce_app_full}-down",
            alarm_description=(
                "critical-event-engine: downtime > 0, or no metrics for 5 min (app stopped) — "
                "no P0 driver alerts are being raised"
            ),
            metric=cloudwatch.Metric(
                namespace="AWS/KinesisAnalytics",
                metric_name="downtime",
                dimensions_map={"Application": _ce_app_full},
                statistic="Maximum",
                period=Duration.minutes(1),
            ),
            threshold=0,
            evaluation_periods=5,
            datapoints_to_alarm=5,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
        )
        ce_down_alarm.add_alarm_action(cw_actions.SnsAction(flink_alarms_topic))

        # Store applications for easy access
        self.applications = {
            'simulator_preprocessor': self.simulator_preprocessor,
            'event_driven_telemetry_processor': self.event_driven_telemetry_processor,
            'telemetry_enhanced_processor': self.telemetry_enhanced_processor,
            'trip_processor': self.trip_processor, 
            'safety_processor': self.safety_processor,
            'maintenance_processor': self.maintenance_processor,
            'fw_telemetry_processor': self.fw_telemetry_processor,
            'oem_telemetry_processor': self.oem_telemetry_processor,
            'critical_event_engine': self.critical_event_engine,
        }
        
        # Every app's code is the key and object version its pins entry names (spec 2026-12-21-flink-code-pins):
        # without this, a CloudFormation update of an app moves it to the shared key's newest object.
        self.pinned_apps = flink_code_pins.apply(self, code_pins)

        # Outputs
        CfnOutput(
            self, "FlinkJarBucketOutput",
            value=self.jar_bucket.bucket_name,
            export_name=f"{construct_id}-jar-bucket"
        )
        
        CfnOutput(
            self, "FlinkJarS3Key",
            value=jar_s3_key,
            export_name=f"{construct_id}-jar-s3-key"
        )
        
        CfnOutput(
            self, "FlinkRoleArn",
            value=self.flink_role.role_arn,
            export_name=f"{construct_id}-flink-role-arn"
        )

        # Platform contract keys (spec 2026-12-17-platform-core-modules, Design § 1).
        _platform_keys.write_platform_keys(self, _manifest_stage, "flink", {
            "flink/jar-bucket": self.jar_bucket.bucket_name,
            "flink/role-arn": self.flink_role.role_arn,
        })
        
        for app_name, app in self.applications.items():
            # Replace underscores with hyphens for export names
            export_name = app_name.replace('_', '-')
            CfnOutput(
                self, f"{app_name.title().replace('_', '')}AppName",
                value=app.application_name,
                export_name=f"{construct_id}-{export_name}-name"
            )
