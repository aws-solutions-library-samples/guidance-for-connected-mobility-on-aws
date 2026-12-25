"""
Telemetry Integration Stack - IoT rules and VPC destinations for MSK connectivity
Based on proven CloudFormation pattern
"""

from aws_cdk import (
    Stack,
    aws_iot as iot,
    aws_iam as iam,
    aws_s3 as s3,
    aws_lambda as lambda_,
    CustomResource,
    RemovalPolicy,
    CfnOutput,
    Duration,
    Fn
)
from constructs import Construct

# OTA pure constant only; no OtaStack reference (spec 2026-12-10-sdv-ota-v1a).
from stacks.ota_stack import CONTROL_TOPIC
from aspects.provisioning_guards import _require_iot_rule_action_hygiene
from stacks import _platform_keys

# Telemetry backup retention (spec 2026-12-19-cost-defects-f1-f2, F2). The backup
# prefixes hold one ~1 KB object per message, ~14K new objects a day on staging
# (1.07M objects, 1.0 GB on 2026-12-14). Expiry, not tiering: S3 Standard-IA and
# Glacier bill a 128 KB minimum per object plus a per-object transition charge,
# so tiering 1 KB objects costs more than keeping them in Standard. Expiry is
# free. Only the two raw-telemetry prefixes expire; table-exports/ (the archived
# DynamoDB tables) is kept.
TELEMETRY_BACKUP_RETENTION_DAYS = 90
TELEMETRY_BACKUP_EXPIRING_PREFIXES = ("raw-telemetry/", "fw-raw-telemetry/")

class TelemetryIntegrationStack(Stack):
    
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        
        # Extract deployment stage from construct_id
        deployment_stage = construct_id.split('-')[1] if '-' in construct_id else 'dev'
        
        # Lookup MSK resources from CloudFormation exports
        msk_stack_name = f"cms-{deployment_stage}-msk"
        
        # Import MSK cluster details from MSK stack outputs
        msk_cluster_arn = Fn.import_value(f"{msk_stack_name}-cluster-arn")
        msk_vpc_id = Fn.import_value(f"{msk_stack_name}-vpc-id") 
        msk_subnet_ids = Fn.split(",", Fn.import_value(f"{msk_stack_name}-private-subnet-ids"))
        msk_security_group_id = Fn.import_value(f"{msk_stack_name}-security-group-id")
        msk_secret_arn = Fn.import_value(f"{msk_stack_name}-iot-user-secret-arn")
        
        # Create Lambda to get MSK bootstrap servers
        bootstrap_lambda_role = iam.Role(
            self, "BootstrapLambdaRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AWSLambdaBasicExecutionRole")
            ],
            inline_policies={
                "MSKAccess": iam.PolicyDocument(
                    statements=[
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=["kafka:GetBootstrapBrokers", "kafka:DescribeCluster"],
                            resources=[msk_cluster_arn]
                        )
                    ]
                )
            }
        )
        
        bootstrap_lambda = lambda_.Function(
            self, "GetBootstrapServers",
            runtime=lambda_.Runtime.PYTHON_3_9,
            handler="index.lambda_handler",
            role=bootstrap_lambda_role,
            timeout=Duration.minutes(2),
            code=lambda_.Code.from_inline("""
import boto3
import cfnresponse
import json

def lambda_handler(event, context):
    try:
        cluster_arn = event['ResourceProperties']['ClusterArn']
        kafka = boto3.client('kafka')
        
        response = kafka.get_bootstrap_brokers(ClusterArn=cluster_arn)
        bootstrap_servers = response['BootstrapBrokerStringSaslScram']
        
        cfnresponse.send(event, context, cfnresponse.SUCCESS, {
            'BootstrapServers': bootstrap_servers
        })
    except Exception as e:
        print(f"Error: {e}")
        cfnresponse.send(event, context, cfnresponse.FAILED, {})
            """)
        )
        
        bootstrap_custom_resource = CustomResource(
            self, "BootstrapServersResource",
            service_token=bootstrap_lambda.function_arn,
            properties={
                "ClusterArn": msk_cluster_arn
            }
        )
        
        msk_bootstrap_servers = bootstrap_custom_resource.get_att_string("BootstrapServers")
        
        # 1. Create VPC ENI role for IoT to MSK connectivity
        self.vpc_eni_role = iam.Role(
            self, "IoTCreateVpcENIRole",
            assumed_by=iam.ServicePrincipal("iot.amazonaws.com"),
            description=f"IoT VPC ENI role for {deployment_stage} MSK connectivity"
        )
        
        # 2. Create VPC destination policy (with all required permissions)
        vpc_policy = iam.ManagedPolicy(
            self, "IoTVpcDestinationPolicy",
            statements=[
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "ec2:CreateNetworkInterface",
                        "ec2:DescribeNetworkInterfaces", 
                        "ec2:DescribeVpcs",
                        "ec2:DeleteNetworkInterface",
                        "ec2:DescribeSubnets",
                        "ec2:DescribeVpcAttribute",
                        "ec2:DescribeSecurityGroups",
                        "ec2:CreateNetworkInterfacePermission",
                        "ec2:CreateTags"
                    ],
                    resources=["*"]
                ),
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "secretsmanager:GetSecretValue",
                        "secretsmanager:DescribeSecret"
                    ],
                    resources=[msk_secret_arn]
                ),
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "kms:Encrypt",
                        "kms:Decrypt",
                        "kms:ReEncrypt*", 
                        "kms:GenerateDataKey*",
                        "kms:DescribeKey"
                    ],
                    resources=[f"arn:aws:kms:{self.region}:{self.account}:key/*"]
                ),
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "logs:CreateLogGroup",
                        "logs:CreateLogStream",
                        "logs:PutLogEvents"
                    ],
                    resources=[f"arn:aws:logs:{self.region}:{self.account}:log-group:/aws/iot/rule/errors:*"]
                ),
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "s3:PutObject",
                        "s3:GetBucketLocation"
                    ],
                    resources=[
                        f"arn:aws:s3:::cms-{deployment_stage}-telemetry-backup-{self.region}-{self.account}",
                        f"arn:aws:s3:::cms-{deployment_stage}-telemetry-backup-{self.region}-{self.account}/*"
                    ]
                ),
                # Add Kafka cluster permissions (critical for VPC destination)
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "kafka-cluster:*Topic*",
                        "kafka-cluster:AlterCluster",
                        "kafka-cluster:Connect",
                        "kafka-cluster:DescribeCluster",
                        "kafka-cluster:ReadData",
                        "kafka-cluster:WriteData",
                        "kafka:DescribeCluster",
                        "kafka:DescribeClusterV2",
                        "kafka:GetBootstrapBrokers"
                    ],
                    resources=[
                        msk_cluster_arn,
                        f"{msk_cluster_arn}/topic/*"
                    ]
                ),
                # OTA (spec 2026-12-10-sdv-ota-v1a, S18, D30): only OtaStack's API and status roles
                # write ota-control and no role here creates, alters or deletes it. The VPC
                # destination carries telemetry topics only, so an unconditioned Deny removes
                # exactly ota-control from the topic/* grant above (D26 C1.3).
                iam.PolicyStatement(
                    sid="DenyOtaControlWriteAndAdmin",
                    effect=iam.Effect.DENY,
                    actions=[
                        "kafka-cluster:WriteData",
                        "kafka-cluster:CreateTopic",
                        "kafka-cluster:AlterTopic",
                        "kafka-cluster:AlterTopicDynamicConfiguration",
                        "kafka-cluster:DeleteTopic",
                    ],
                    resources=[f"arn:aws:kafka:{self.region}:{self.account}:topic/*/*/{CONTROL_TOPIC}"]
                ),
                # Security cycle 2 (cdk W-A): AlterCluster authorizes CreateAcls/DeleteAcls, so the AlterCluster grant
                # above could delete the ota-control SCRAM DENY ACL. The IoT rule action uses SCRAM and never calls it.
                iam.PolicyStatement(
                    sid="DenyKafkaAclAdmin",
                    effect=iam.Effect.DENY,
                    actions=["kafka-cluster:AlterCluster"],
                    resources=[f"arn:aws:kafka:{self.region}:{self.account}:cluster/*/*", "*"]
                )
            ],
            roles=[self.vpc_eni_role]
        )
        
        # 3. Create MSK secret access role
        self.msk_secret_role = iam.Role(
            self, "IoTMSKSecretRuleRole",
            description=f"IoT Rules MSK SCRAM role for {deployment_stage}",
            assumed_by=iam.ServicePrincipal("iot.amazonaws.com")
        )
        
        # 4. Create MSK secret policy
        secret_policy = iam.ManagedPolicy(
            self, "IoTMSKSecretPolicy",
            statements=[
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "secretsmanager:GetSecretValue",
                        "secretsmanager:DescribeSecret"
                    ],
                    resources=[msk_secret_arn]
                ),
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "kms:Encrypt",
                        "kms:Decrypt",
                        "kms:ReEncrypt*", 
                        "kms:GenerateDataKey*",
                        "kms:DescribeKey"
                    ],
                    resources=[f"arn:aws:kms:{self.region}:{self.account}:key/*"]
                )
            ],
            roles=[self.msk_secret_role]
        )
        
        # 5. Create S3 bucket for telemetry backup
        bucket_name = f"cms-{deployment_stage}-telemetry-backup-{self.region}-{self.account}"
        self.telemetry_bucket = s3.Bucket(
            self, "TelemetryBackupBucket",
            bucket_name=bucket_name,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
            lifecycle_rules=[
                s3.LifecycleRule(
                    id=f"expire-{prefix.rstrip('/')}",
                    prefix=prefix,
                    expiration=Duration.days(TELEMETRY_BACKUP_RETENTION_DAYS),
                    abort_incomplete_multipart_upload_after=Duration.days(1),
                )
                for prefix in TELEMETRY_BACKUP_EXPIRING_PREFIXES
            ],
        )
        
        # 6. Create VPC destination (always create for proper integration)
        self.vpc_destination = iot.CfnTopicRuleDestination(
            self, "TopicRuleVpcDestination",
            vpc_properties=iot.CfnTopicRuleDestination.VpcDestinationPropertiesProperty(
                vpc_id=msk_vpc_id,
                subnet_ids=msk_subnet_ids,
                security_groups=[msk_security_group_id],
                role_arn=self.vpc_eni_role.role_arn
            )
        )
        # Explicit dependency on policy
        self.vpc_destination.node.add_dependency(vpc_policy)
        vpc_destination_arn = self.vpc_destination.ref
        
        # 7. Create IoT rule (with Kafka, S3, and error actions)
        self.msk_rule = iot.CfnTopicRule(
            self, "MSKRule",
            rule_name=f"cms_{deployment_stage}_iot_msk_rule",
            topic_rule_payload=iot.CfnTopicRule.TopicRulePayloadProperty(
                sql=f"SELECT * FROM 'cms/{deployment_stage}/telemetry/+'",
                description="Route simulator telemetry to MSK cms-telemetry-raw (basic ingest)",
                aws_iot_sql_version="2016-03-23",
                actions=[
                    iot.CfnTopicRule.ActionProperty(
                        kafka=iot.CfnTopicRule.KafkaActionProperty(
                            destination_arn=vpc_destination_arn,
                            topic="cms-telemetry-raw",
                            client_properties={
                                "sasl.mechanism": "SCRAM-SHA-512",
                                "security.protocol": "SASL_SSL", 
                                "bootstrap.servers": msk_bootstrap_servers,
                                "sasl.scram.username": f"${{get_secret(\"{msk_secret_arn}\", \"SecretString\", \"username\", \"{self.vpc_eni_role.role_arn}\")}}",
                                "sasl.scram.password": f"${{get_secret(\"{msk_secret_arn}\", \"SecretString\", \"password\", \"{self.vpc_eni_role.role_arn}\")}}"
                            }
                        )
                    ),
                    iot.CfnTopicRule.ActionProperty(
                        s3=iot.CfnTopicRule.S3ActionProperty(
                            role_arn=self.vpc_eni_role.role_arn,
                            bucket_name=bucket_name,
                            # parse_time(fmt, timestamp()) formats; timestamp("yyyy") does
                            # not (it is epoch ms, so every message made its own
                            # year=<ms>/... partition). Same fix as the FWE rule in
                            # fwe_telemetry_stack.py. Spec 2026-12-19-cost-defects-f1-f2, F2;
                            # pinned by tests/test_telemetry_backup_bucket.py.
                            key=(
                                "raw-telemetry/"
                                "year=${parse_time(\"yyyy\", timestamp())}/"
                                "month=${parse_time(\"MM\", timestamp())}/"
                                "day=${parse_time(\"dd\", timestamp())}/"
                                "hour=${parse_time(\"HH\", timestamp())}/"
                                "${clientId()}-${timestamp()}.json"
                            )
                        )
                    )
                ],
                error_action=iot.CfnTopicRule.ActionProperty(
                    cloudwatch_logs=iot.CfnTopicRule.CloudwatchLogsActionProperty(
                        role_arn=self.vpc_eni_role.role_arn,
                        log_group_name="/aws/iot/rule/errors"
                    )
                )
            )
        )
        
        # Synth guard (as for the FWE rule): keep the Kafka and S3 actions, and refuse
        # the non-formatting timestamp("<fmt>") idiom in any action string.
        _require_iot_rule_action_hygiene(
            rule_name=f"cms_{deployment_stage}_iot_msk_rule",
            actions=self.msk_rule.topic_rule_payload.actions,
            required_action_kinds={"kafka", "s3"},
        )

        # 8. IoT rule routing CS portal simulator output to the OEM2 product topic.
        #    SQL is SELECT * — the payload is an opaque gzip+base64 blob and must
        #    pass through intact. Any column projection rewrites the message as a
        #    JSON object and destroys the compressed body (see decisions.md).
        #    vehicleId already sits inside the compressed payload; no topic
        #    projection is needed.
        self.cs_product_meridian_ev_rule = iot.CfnTopicRule(
            self, "CSProductMeridianEvRule",
            rule_name=f"cms_{deployment_stage}_cs_product_meridian_ev_rule",
            topic_rule_payload=iot.CfnTopicRule.TopicRulePayloadProperty(
                sql=f"SELECT * FROM 'cms/{deployment_stage}/telemetry/+'",
                description="Route CS portal simulator telemetry to MSK cs-product-meridian-ev",
                aws_iot_sql_version="2016-03-23",
                actions=[
                    iot.CfnTopicRule.ActionProperty(
                        kafka=iot.CfnTopicRule.KafkaActionProperty(
                            destination_arn=vpc_destination_arn,
                            topic="cs-product-meridian-ev",
                            client_properties={
                                "sasl.mechanism": "SCRAM-SHA-512",
                                "security.protocol": "SASL_SSL",
                                "bootstrap.servers": msk_bootstrap_servers,
                                "sasl.scram.username": f"${{get_secret(\"{msk_secret_arn}\", \"SecretString\", \"username\", \"{self.vpc_eni_role.role_arn}\")}}",
                                "sasl.scram.password": f"${{get_secret(\"{msk_secret_arn}\", \"SecretString\", \"password\", \"{self.vpc_eni_role.role_arn}\")}}"
                            }
                        )
                    )
                ],
                error_action=iot.CfnTopicRule.ActionProperty(
                    cloudwatch_logs=iot.CfnTopicRule.CloudwatchLogsActionProperty(
                        role_arn=self.vpc_eni_role.role_arn,
                        log_group_name="/aws/iot/rule/errors"
                    )
                )
            )
        )

        # Custom resource to update SCRAM secret KMS key policy for IoT role access
        kms_policy_lambda = lambda_.Function(
            self, "KMSPolicyUpdateFunction",
            runtime=lambda_.Runtime.PYTHON_3_9,
            handler="index.handler",
            timeout=Duration.minutes(5),
            code=lambda_.Code.from_inline("""
import boto3
import json
import cfnresponse

def handler(event, context):
    try:
        if event['RequestType'] == 'Create' or event['RequestType'] == 'Update':
            secrets_client = boto3.client('secretsmanager')
            kms_client = boto3.client('kms')
            
            secret_arn = event['ResourceProperties']['SecretArn']
            iot_role_arn = event['ResourceProperties']['IoTRoleArn']
            
            # Get secret details to find KMS key
            secret_details = secrets_client.describe_secret(SecretId=secret_arn)
            key_id = secret_details['KmsKeyId']
            
            # Get current policy
            current_policy = kms_client.get_key_policy(KeyId=key_id, PolicyName='default')
            policy_doc = json.loads(current_policy['Policy'])
            
            # Add IoT role statement if not exists
            iot_statement = {
                "Sid": "Allow IoT Core role direct access to decrypt SCRAM secrets",
                "Effect": "Allow",
                "Principal": {"AWS": iot_role_arn},
                "Action": ["kms:Decrypt", "kms:DescribeKey"],
                "Resource": "*"
            }
            
            # Check if statement already exists
            exists = any(stmt.get('Sid') == iot_statement['Sid'] for stmt in policy_doc['Statement'])
            
            if not exists:
                policy_doc['Statement'].append(iot_statement)
                
                # Update policy
                kms_client.put_key_policy(
                    KeyId=key_id,
                    PolicyName='default',
                    Policy=json.dumps(policy_doc)
                )
                print(f"Updated KMS key policy for {key_id}")
            else:
                print(f"IoT role already has access to KMS key {key_id}")
                
        cfnresponse.send(event, context, cfnresponse.SUCCESS, {})
        
    except Exception as e:
        print(f"Error: {str(e)}")
        cfnresponse.send(event, context, cfnresponse.FAILED, {})
            """),
            initial_policy=[
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "kms:GetKeyPolicy",
                        "kms:PutKeyPolicy",
                        "kms:DescribeKey"
                    ],
                    resources=["*"]
                ),
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "secretsmanager:DescribeSecret"
                    ],
                    resources=[msk_secret_arn]
                ),
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "logs:CreateLogGroup",
                        "logs:CreateLogStream", 
                        "logs:PutLogEvents"
                    ],
                    resources=["*"]
                )
            ]
        )
        
        # Custom resource to update KMS policy
        kms_policy_custom_resource = CustomResource(
            self, "KMSPolicyUpdateResource",
            service_token=kms_policy_lambda.function_arn,
            properties={
                "SecretArn": msk_secret_arn,
                "IoTRoleArn": self.vpc_eni_role.role_arn
            }
        )
        
        # Ensure this runs after the IoT role is created
        kms_policy_custom_resource.node.add_dependency(self.vpc_eni_role)
        
        # Outputs
        CfnOutput(
            self, "VpcDestinationArn",
            value=vpc_destination_arn,
            export_name=f"{construct_id}-vpc-destination-arn"
        )
        
        CfnOutput(
            self, "IoTRuleName", 
            value=self.msk_rule.ref,
            export_name=f"{construct_id}-iot-rule-name"
        )
        
        CfnOutput(
            self, "IoTRoleArn",
            value=self.vpc_eni_role.role_arn,
            export_name=f"{construct_id}-iot-role-arn"
        )
        
        CfnOutput(
            self, "BootstrapServersOutput",
            value=msk_bootstrap_servers,
            export_name=f"{construct_id}-bootstrap-servers"
        )

        # Platform contract keys (spec 2026-12-17-platform-core-modules, Design § 1).
        _platform_keys.write_platform_keys(self, deployment_stage, "telemetry-integration", {
            "iot/vpc-destination-arn": vpc_destination_arn,
            "msk/scram-bootstrap": msk_bootstrap_servers,
        })
