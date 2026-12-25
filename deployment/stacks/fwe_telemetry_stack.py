"""FWE Telemetry Stack — CMS-native processing of FleetWise Edge agent data.

This stack does NOT depend on the AWS IoT FleetWise managed service (which
is closed to new customers as of April 30, 2026; AWS recommends this repo
as the replacement). It receives telemetry sent by the open-source AWS
IoT FleetWise Edge (FWE) agent over MQTT to IoT Core, decodes the protobuf
format in CMS's own Flink CampaignSyncProcessor, and stores campaigns +
decoder manifests in DynamoDB.

All services used (IoT Core, KDA / Apache Flink, EC2 VPC, CloudWatch Logs,
IAM) are universally available — including us-west-2.

Key components:
- IoT rules for FWE protobuf telemetry + checkin
- VPC endpoints for IoT Data Plane
- CampaignSyncProcessor Flink app (resolves active campaigns from DynamoDB,
  pushes decoder manifests + collection schemes to FWE agents via MQTT)
- IAM policies

Deployment: As of spec 2026-09-25-cms-fleetwise-consolidation, this stack deploys
unconditionally in every stage (previously was opt-in via environment variable).
"""

import os
from pathlib import Path

import yaml as _yaml

from aws_cdk import (
    Annotations,
    Stack,
    aws_iot as iot,
    aws_iam as iam,
    aws_ec2 as ec2,
    aws_logs as logs,
    aws_logs_destinations as logs_destinations,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_kinesisanalyticsv2 as kinesisanalytics,
    aws_sns as sns,
    custom_resources as cr,
    CfnOutput,
    Duration,
    Fn,
    RemovalPolicy,
)
from constructs import Construct


from aspects.provisioning_guards import _require_iot_rule_action_hygiene
from stacks import flink_code_pins
from stacks.campaign_scripts import CampaignScripts
from stacks import _platform_keys
from stacks._stage_config import read_stage_bool, read_stage_setting


# Stored per stage in deployment/config/<stage>.env (tracked, publish-excluded), read at
# synth. A context flag or a hard-coded "true" would be reverted by the next deploy that
# omits it, or would turn LKS sync on in deployments that never create the LKS tables
# (every check-in would then log a failed read). Spec 2026-12-01-fwe-last-known-state T6.3.
LKS_SYNC_ENABLED_KEY = "LKS_SYNC_ENABLED"


def lks_sync_enabled_property(stage: str, region: str) -> str:
    """Value of the Flink property ``lks.sync.enabled`` for ``stage`` in ``region``.

    "true" only when ``deployment/config/<stage>.env`` stores ``LKS_SYNC_ENABLED=true``
    and ``region`` is that file's ``AWS_REGION``. The same stage name deployed in another
    region gets "false": the clean-deploy harness deploys ``staging`` in ap-northeast-1
    without the LKS stack. "false" when the file, the key or ``AWS_REGION`` is absent.
    Any stored flag value other than true/false raises ValueError (``read_stage_bool``),
    so a typo fails the synth.
    """
    if read_stage_bool(stage, LKS_SYNC_ENABLED_KEY) is not True:
        return "false"
    home_region = read_stage_setting(stage, "AWS_REGION")
    return "true" if home_region and home_region == region else "false"


_AGENT_FEATURE_KEYS = ("custom_function_examples", "named_signal_interface", "store_and_forward")
_AGENT_FEATURE_KEYS_S4 = ("obd_pids", "someip_collection", "uds_dtc_fetch", "condition_based_fetch", "include_active_dtcs")
# Optional flags: absent reads as false, which is the refusing direction; present must still be a YAML boolean.
# python_custom_functions: spec 2026-12-23-fwe-python-custom-functions D4.
_AGENT_FEATURE_KEYS_OPTIONAL = ("python_custom_functions",)
_AGENT_CAP_KEYS = ("max_partition_bytes", "max_car_bytes", "forward_records_per_s", "max_time_to_live_seconds")
_UINT32_MAX: int = 2 ** 32  # exclusive bound; FWE's minimumTimeToLive field is uint32 seconds


def _agent_feature_properties(yaml_path: str) -> dict:
    """Load ``fwe_agent.yaml`` and return the six Flink app properties for AgentFeatures.

    Boolean features are serialised as ``"true"``/``"false"`` strings — Flink
    ``ParameterTool`` reads them as strings and ``AgentFeatures.fromParams``
    compares each with the exact string ``"true"``.

    Byte-cap and time-cap values are serialised as decimal strings because Flink application
    properties are always string-typed.

    The synth test compares the property map's values with this helper's output for the repo YAML.

    Every feature flag must be a YAML boolean and every cap a positive integer; anything else (a quoted
    ``"false"``, ``"no"``, a number) refuses synth.  A truthiness test would turn a quoted ``"false"`` on for the
    Flink processor while the Lambda, which reads the JSON copy with ``is not True``, keeps it off (review g4-5
    cycle 1 W3).  ``sync_fwe_agent_config.py --check`` applies the same rule.
    ``max_time_to_live_seconds`` is additionally required to be below 2^32 (FWE's field is uint32 seconds).
    """
    cfg = _yaml.safe_load(Path(yaml_path).read_text())
    features = cfg.get("features") if isinstance(cfg, dict) else None
    snf = cfg.get("store_and_forward") if isinstance(cfg, dict) else None
    if not isinstance(features, dict) or not isinstance(snf, dict):
        raise ValueError(f"{yaml_path}: 'features' and 'store_and_forward' must be mappings")
    for key in _AGENT_FEATURE_KEYS:
        if not isinstance(features.get(key), bool):
            raise ValueError(f"{yaml_path}: features.{key} must be true or false (unquoted), "
                             f"got {features.get(key)!r}")
    # Stage-4 feature flags (spec 2026-12-02-fwe-edge-interfaces D9): required, like 2a's. No default: an absent
    # uds_dtc_fetch read as false would make the sync processor refuse every live UDS fetch row.
    s4_props = {}
    for key in _AGENT_FEATURE_KEYS_S4:
        val = features.get(key)
        if not isinstance(val, bool):
            raise ValueError(f"{yaml_path}: features.{key} must be true or false (unquoted), got {val!r}")
        else:
            s4_props[f"fwe.feature.{key}"] = "true" if val is True else "false"
    for key in _AGENT_FEATURE_KEYS_OPTIONAL:
        val = features.get(key, False)
        if not isinstance(val, bool):
            raise ValueError(f"{yaml_path}: features.{key} must be true or false (unquoted), got {val!r}")
        s4_props[f"fwe.feature.{key}"] = "true" if val is True else "false"
    for key in _AGENT_CAP_KEYS:
        v = snf.get(key)
        if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            raise ValueError(f"{yaml_path}: store_and_forward.{key} must be a positive integer, got {v!r}")
        if key == "max_time_to_live_seconds" and v >= _UINT32_MAX:
            raise ValueError(
                f"{yaml_path}: store_and_forward.{key} must be below 2^32 seconds (FWE uint32 field), got {v!r}"
            )
    return {
        "fwe.feature.custom_function_examples": "true" if features["custom_function_examples"] is True else "false",
        "fwe.feature.named_signal_interface":   "true" if features["named_signal_interface"] is True else "false",
        "fwe.feature.store_and_forward":        "true" if features["store_and_forward"] is True else "false",
        "fwe.snf.max_partition_bytes":          str(snf["max_partition_bytes"]),
        "fwe.snf.max_car_bytes":               str(snf["max_car_bytes"]),
        "fwe.snf.max_time_to_live_seconds":    str(snf["max_time_to_live_seconds"]),
        **s4_props,  # Stage-4 feature flags
    }


def _collection_profile_properties(yaml_path: str) -> dict:
    """Load ``fwe_collection_profiles.yaml`` and return the sample-buffer-cap Flink app property.

    ``limits.cms_sample_buffer_cap`` is the per-signal maxSampleCount cap validated by
    ``CampaignSchemeValidator.SAMPLE_BUFFER_OVER_CAP`` (T8.3 spec D7).  It must be a
    positive integer — bool, non-int, missing, or <= 0 all refuse synth.

    The returned dict is spread into the CampaignSyncProcessor property map alongside
    the values from ``_agent_feature_properties``.
    """
    cfg = _yaml.safe_load(Path(yaml_path).read_text())
    limits = cfg.get("limits") if isinstance(cfg, dict) else None
    if not isinstance(limits, dict) or "cms_sample_buffer_cap" not in limits:
        raise ValueError(
            f"{yaml_path}: limits.cms_sample_buffer_cap is required (T8.3 spec D7)"
        )
    cap = limits["cms_sample_buffer_cap"]
    if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
        raise ValueError(
            f"{yaml_path}: limits.cms_sample_buffer_cap must be a positive integer, got {cap!r}"
        )
    return {"fwe.sample_buffer_cap": str(cap)}


class FweTelemetryStack(Stack):

    def __init__(self, scope: Construct, construct_id: str,
                 code_pins: "dict[str, flink_code_pins.Pin] | None" = None, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        self._code_pins = code_pins  # applied at the end, after the campaign-sync app exists

        stage = construct_id.split('-')[1] if '-' in construct_id else 'dev'
        lks_sync_enabled = lks_sync_enabled_property(stage, self.region)
        if lks_sync_enabled == "false" and read_stage_bool(stage, LKS_SYNC_ENABLED_KEY) is True:
            # Stored on, synthesized off: the stage file's AWS_REGION is missing, written in a
            # shell form, or another region (the clean-deploy harness). Say so at synth.
            Annotations.of(self).add_warning_v2(
                "cms:LksSyncNotApplied",
                f"deployment/config/{stage}.env sets {LKS_SYNC_ENABLED_KEY}=true, but lks.sync.enabled "
                f"is false here: the file's AWS_REGION is "
                f"{read_stage_setting(stage, 'AWS_REGION')!r}, this stack's region is {self.region!r}."
            )

        msk_stack = f"cms-{stage}-msk"
        flink_stack = f"cms-{stage}-flink"
        telemetry_stack = f"cms-{stage}-telemetry-integration"

        # ── Imports from other stacks ─────────────────────────────────────
        msk_vpc_id = Fn.import_value(f"{msk_stack}-vpc-id")
        msk_subnet_ids = Fn.split(",", Fn.import_value(f"{msk_stack}-private-subnet-ids"))
        msk_sg_id = Fn.import_value(f"{msk_stack}-security-group-id")
        msk_secret_arn = Fn.import_value(f"{msk_stack}-iot-user-secret-arn")
        msk_route_table_ids = Fn.split(",", Fn.import_value(f"{msk_stack}-private-route-table-ids"))
        msk_bootstrap = Fn.import_value(f"{telemetry_stack}-bootstrap-servers")
        flink_role_arn = Fn.import_value(f"{flink_stack}-flink-role-arn")
        flink_jar_bucket = Fn.import_value(f"{flink_stack}-jar-bucket")
        flink_jar_key = Fn.import_value(f"{flink_stack}-jar-s3-key")
        vpc_destination_arn = Fn.import_value(f"{telemetry_stack}-vpc-destination-arn")
        iot_role_arn = Fn.import_value(f"{telemetry_stack}-iot-role-arn")

        # ── Discover IoT ATS endpoint via SDK call ─────────────────────────
        iot_endpoint_cr = cr.AwsCustomResource(
            self, "IoTEndpointCR",
            on_create=cr.AwsSdkCall(
                service="IoT",
                action="describeEndpoint",
                parameters={"endpointType": "iot:Data-ATS"},
                physical_resource_id=cr.PhysicalResourceId.of("IoTEndpoint"),
            ),
            policy=cr.AwsCustomResourcePolicy.from_sdk_calls(
                resources=cr.AwsCustomResourcePolicy.ANY_RESOURCE,
            ),
        )
        iot_ats_endpoint = iot_endpoint_cr.get_response_field("endpointAddress")

        # ── Campaign Python scripts (spec 2026-12-23-fwe-python-custom-functions D6) ──
        # Bucket + read-only car role + IoT role alias for FWE's MicroPython custom functions.
        self.campaign_scripts = CampaignScripts(self, "CampaignScripts", stage=stage)

        # ── VPC Endpoint: IoT Data Plane ──────────────────────────────────
        # Needed for Flink (in VPC) to publish to IoT Core
        iot_data_vpce = ec2.CfnVPCEndpoint(
            self, "IoTDataVpcEndpoint",
            vpc_id=msk_vpc_id,
            service_name=f"com.amazonaws.{self.region}.iot.data",
            vpc_endpoint_type="Interface",
            subnet_ids=[Fn.select(1, msk_subnet_ids)],  # Use 2nd subnet (1st may be in unsupported AZ for iot.data)
            security_group_ids=[msk_sg_id],
            private_dns_enabled=False,
        )

        # S3 and DynamoDB VPC endpoints are created in the MSK stack (single VPC architecture)

        # ── Security Group: allow HTTPS from Flink to VPC endpoints ───────
        sg_https_rule = ec2.CfnSecurityGroupIngress(
            self, "FlinkToVpceHttps",
            group_id=msk_sg_id,
            ip_protocol="tcp",
            from_port=443,
            to_port=443,
            source_security_group_id=msk_sg_id,
            description="Allow HTTPS from Flink to VPC endpoints (IoT Data Plane)"
        )

        # ── IoT Rule: FWE Telemetry → MSK fw-telemetry-raw ───────────────
        fw_telemetry_rule = iot.CfnTopicRule(
            self, "FWTelemetryRule",
            rule_name=f"fw_{stage}_iot_msk_rule",
            topic_rule_payload=iot.CfnTopicRule.TopicRulePayloadProperty(
                aws_iot_sql_version="2016-03-23",
                sql="SELECT encode(*, 'base64') AS data, topic(4) AS vehicleId, timestamp() AS ts FROM 'cms/fleetwise/vehicles/+/signals'",
                description="Route FWE protobuf telemetry to MSK fw-telemetry-raw",
                actions=[
                    iot.CfnTopicRule.ActionProperty(
                        kafka=iot.CfnTopicRule.KafkaActionProperty(
                            destination_arn=vpc_destination_arn,
                            topic="fw-telemetry-raw",
                            # Key by VIN (topic segment 4, same as vehicleId in
                            # the SQL) so one vehicle's records stay on one
                            # partition, in order. Guarded by
                            # tests/test_fwe_telemetry_rule_kafka_key.py.
                            key="${topic(4)}",
                            client_properties={
                                "bootstrap.servers": msk_bootstrap,
                                "sasl.mechanism": "SCRAM-SHA-512",
                                "security.protocol": "SASL_SSL",
                                "sasl.scram.username": f"${{get_secret(\"{msk_secret_arn}\", \"SecretString\", \"username\", \"{iot_role_arn}\")}}",
                                "sasl.scram.password": f"${{get_secret(\"{msk_secret_arn}\", \"SecretString\", \"password\", \"{iot_role_arn}\")}}"
                            }
                        )
                    ),
                    # ── S3 raw-telemetry backup ────────────────────────────
                    # BROUGHT INTO IaC 2026-09-01. This action was configured
                    # out of band and existed nowhere in source, so the next
                    # deploy of this stack would have DELETED it — CloudFormation
                    # enforces template state over out-of-band configuration.
                    # That is the same mechanism as the 2026-08-11 outage which
                    # removed the Cognito AmazonFederateIdP and locked out 9
                    # platform-admins with UPDATE_COMPLETE and no error.
                    # See issues/2026-09-01-fwe-telemetry-s3-action-iac-drift/.
                    # User confirmed 2026-09-01 the backup is wanted.
                    #
                    # KEY FIX: the drifted action used ${timestamp("yyyy")}.
                    # AWS IoT SQL's timestamp() takes NO format argument — it
                    # returns epoch milliseconds — so all four partition values
                    # were the same integer and every message created its own
                    # partition (~145k single-object partitions, none queryable
                    # by date). parse_time(fmt, timestamp()) is the function
                    # that actually formats. Objects written from this deploy
                    # forward land in real Hive partitions; the ~145k historical
                    # objects keep their epoch-named partitions and are a
                    # separate, deliberate cleanup decision.
                    #
                    # IAM: the imported IoT role is already granted s3:PutObject
                    # on this bucket by telemetry_integration_stack.py:157-158.
                    # No new grant required.
                    #
                    # UNIQUE PER UPLOAD (issue 2026-12-07-telemetry-upload-key-
                    # collision-same-event-time): timestamp() is the receive ms,
                    # and two campaigns triggered by one CAN frame usually arrive
                    # in the same ms, so "<vin>-<ts>.json" kept only one of them.
                    # The suffix is the SHA-256 of the object's own "data" field
                    # (the same encode(*, 'base64') the SQL selects), so different
                    # uploads get different keys and a reader can check it. It sits
                    # after a "." and has no "-", so readers that list by
                    # ".../<vin>-" and parse int(key.rsplit('-', 1)[-1].split('.', 1)[0])
                    # still get the receive ms. Guarded by
                    # tests/test_fwe_telemetry_rule_s3_key.py.
                    iot.CfnTopicRule.ActionProperty(
                        s3=iot.CfnTopicRule.S3ActionProperty(
                            role_arn=iot_role_arn,
                            bucket_name=f"cms-{stage}-telemetry-backup-{self.region}-{self.account}",
                            key=(
                                "fw-raw-telemetry/"
                                "year=${parse_time(\"yyyy\", timestamp())}/"
                                "month=${parse_time(\"MM\", timestamp())}/"
                                "day=${parse_time(\"dd\", timestamp())}/"
                                "hour=${parse_time(\"HH\", timestamp())}/"
                                "${topic(4)}-${timestamp()}.${sha256(encode(*, 'base64'))}.json"
                            ),
                        )
                    ),
                ]
            )
        )

        # Synth guard: this rule MUST keep both actions. The S3 backup was
        # previously configured out of band and a deploy would have deleted it
        # (issues/2026-09-01-fwe-telemetry-s3-action-iac-drift/). Also refuses the
        # non-formatting timestamp("<fmt>") idiom that produced ~145k bogus
        # partitions.
        _require_iot_rule_action_hygiene(
            rule_name=f"fw_{stage}_iot_msk_rule",
            actions=fw_telemetry_rule.topic_rule_payload.actions,
            required_action_kinds={"kafka", "s3"},
        )

        # ── IoT Rule: FWE Checkin → MSK fw-checkin ────────────────────────
        fw_checkin_rule = iot.CfnTopicRule(
            self, "FWCheckinRule",
            rule_name=f"fw_{stage}_checkin_rule",
            topic_rule_payload=iot.CfnTopicRule.TopicRulePayloadProperty(
                aws_iot_sql_version="2016-03-23",
                sql="SELECT encode(*, 'base64') AS data, topic(4) AS thingName, timestamp() AS ts FROM 'cms/fleetwise/vehicles/+/checkins'",
                description="Route FWE checkin protobuf to MSK fw-checkin",
                actions=[
                    iot.CfnTopicRule.ActionProperty(
                        kafka=iot.CfnTopicRule.KafkaActionProperty(
                            destination_arn=vpc_destination_arn,
                            topic="fw-checkin",
                            client_properties={
                                "bootstrap.servers": msk_bootstrap,
                                "sasl.mechanism": "SCRAM-SHA-512",
                                "security.protocol": "SASL_SSL",
                                "sasl.scram.username": f"${{get_secret(\"{msk_secret_arn}\", \"SecretString\", \"username\", \"{iot_role_arn}\")}}",
                                "sasl.scram.password": f"${{get_secret(\"{msk_secret_arn}\", \"SecretString\", \"password\", \"{iot_role_arn}\")}}"
                            }
                        )
                    )
                ]
            )
        )

        # ── IAM: Flink CampaignSync permissions ──────────────────────────
        campaign_sync_policy = iam.CfnManagedPolicy(
            self, "FlinkCampaignSyncPolicy",
            managed_policy_name=f"FlinkCampaignSyncAccess-{stage}-{self.region}",
            roles=[Fn.select(1, Fn.split("/", flink_role_arn))],  # Extract role name from ARN
            policy_document={
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": "iot:Publish",
                        "Resource": [
                            f"arn:aws:iot:{self.region}:{self.account}:topic/cms/fleetwise/vehicles/*/decoder_manifests",
                            f"arn:aws:iot:{self.region}:{self.account}:topic/cms/fleetwise/vehicles/*/collection_schemes"
                        ]
                    },
                    {
                        "Effect": "Allow",
                        "Action": ["s3:GetObject"],
                        "Resource": f"arn:aws:s3:::cms-{stage}-transform-manifests-{self.region}-{self.account}/campaigns/*"
                    },
                    {
                        "Effect": "Allow",
                        "Action": ["dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan"],
                        "Resource": [
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{stage}-decoder-manifest",
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{stage}-decoder-manifest/index/*",
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{stage}-campaigns",
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{stage}-campaigns/index/*",
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{stage}-signal-catalog",
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{stage}-storage-vehicles",
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{stage}-storage-vehicles/index/*"
                        ]
                    },
                    {
                        "Effect": "Allow",
                        "Action": ["s3:GetObject"],
                        "Resource": [
                            f"arn:aws:s3:::cms-{stage}-transform-manifests-{self.region}-{self.account}/campaigns/*",
                        ]
                    },
                    # T3.4: per-model manifest objects `fwe-manifests/<base>/<hash>.bin`
                    # in the Flink jar bucket. The CampaignSyncProcessor
                    # VehicleModelLoader reads this path at startup.  Scoped to the
                    # exact prefix — not the whole bucket — per MUST 1.
                    {
                        "Effect": "Allow",
                        "Action": ["s3:GetObject"],
                        "Resource": Fn.join("", [
                            "arn:aws:s3:::", flink_jar_bucket, "/fwe-manifests/*"
                        ])
                    },
                    # T3.4: model-manifest table — Scan only (Java VehicleModelLoader
                    # issues a full Scan to load all model entries at startup; a Query
                    # would require a GSI key the caller does not have).  Scoped to
                    # the exact table ARN; no index, no wildcard.
                    {
                        "Effect": "Allow",
                        "Action": ["dynamodb:Scan"],
                        "Resource": f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{stage}-model-manifest"
                    },
                    # T3.4: per-car campaign status table and its campaignId-index.
                    # CampaignSyncProcessor writes sync state (PutItem/UpdateItem),
                    # reads it (GetItem), and queries by campaignId (Query on index).
                    {
                        "Effect": "Allow",
                        "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query"],
                        "Resource": [
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{stage}-vehicle-campaign-status",
                            f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{stage}-vehicle-campaign-status/index/campaignId-index"
                        ]
                    },
                    # ── LKS: publish config updates to vehicles ────────────
                    {
                        "Sid": "LksIotPublishConfig",
                        "Effect": "Allow",
                        "Action": "iot:Publish",
                        "Resource": f"arn:aws:iot:{self.region}:{self.account}:topic/cms/fleetwise/vehicles/*/last_known_states/config"
                    },
                    # ── LKS: read/update per-vehicle state ─────────────────
                    {
                        "Sid": "LksVehicleStateReadWrite",
                        "Effect": "Allow",
                        "Action": ["dynamodb:GetItem", "dynamodb:UpdateItem"],
                        "Resource": f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{stage}-lks-vehicle-state"
                    },
                    # ── LKS: read state templates (table: Scan+GetItem) ───
                    # LksSyncStore calls Scan and GetItem on the base table.
                    # Query is NOT needed on the base table; splitting avoids
                    # granting Query on the table and Scan/GetItem on the index
                    # (B-S1 / review-g3b-cycle1 Suggestion S1).
                    {
                        "Sid": "LksStateTemplatesRead",
                        "Effect": "Allow",
                        "Action": ["dynamodb:Scan", "dynamodb:GetItem"],
                        "Resource": f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{stage}-state-templates"
                    },
                    # ── LKS: query vin-index (vin-index: Query only) ───────
                    # LksSyncStore calls Query on vin-index only.
                    {
                        "Sid": "LksVinIndexQuery",
                        "Effect": "Allow",
                        "Action": ["dynamodb:Query"],
                        "Resource": f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{stage}-state-templates/index/vin-index"
                    },
                ]
            }
        )

        # ── Flink App: CampaignSyncProcessor ─────────────────────────────
        sync_log_group = logs.LogGroup(
            self, "CampaignSyncLogGroup",
            log_group_name=f"/aws/kinesis-analytics/cms-{stage}-flink-campaign-sync-processor",
            removal_policy=RemovalPolicy.DESTROY,
            retention=logs.RetentionDays.TWO_WEEKS,
        )
        sync_log_stream = logs.LogStream(
            self, "CampaignSyncLogStream",
            log_group=sync_log_group,
            log_stream_name="flink-log-stream"
        )

        # Bootstrap servers for IAM auth (port 9098)
        # The MSK export uses SCRAM port; we need IAM port for Flink
        # Flink apps use IAM auth, so we construct the IAM bootstrap from the SCRAM one
        # by replacing port 9096 with 9098
        iam_bootstrap = Fn.join("", [
            Fn.select(0, Fn.split(":9096", Fn.select(0, Fn.split(",", msk_bootstrap)))),
            ":9098,",
            Fn.select(0, Fn.split(":9096", Fn.select(1, Fn.split(",", msk_bootstrap)))),
            ":9098"
        ])

        campaign_sync_app = kinesisanalytics.CfnApplication(
            self, "CampaignSyncProcessor",
            application_name=f"cms-{stage}-flink-campaign-sync-processor",
            runtime_environment="FLINK-1_18",
            service_execution_role=flink_role_arn,
            application_description="Processes FWE checkins and delivers decoder manifest + collection schemes via IoT Core",
            # Typed ApplicationConfigurationProperty (snake_case). DO NOT pass a raw
            # dict with PascalCase top-level keys — CDK's jsii Python layer SILENTLY
            # DROPS unknown PascalCase keys at this level, leaving
            # ApplicationConfiguration: {} in the synthesized template. The KDA app
            # then creates with empty config — JobManager comes up RUNNING but the
            # job graph crash-loops on Kafka metadata fetch (no VpcConfigurations,
            # no env properties → no MSK connectivity, no input.topic).
            # Confirmed root cause of the 2026-06-15 Tokyo "campaigns Pending sync"
            # bug — see issues/2026-06-16-fleetwise-cdk-pascalcase-app-config-dropped/
            # for the live capture. Same trap documented at flink_stack.py § "Typed
            # ApplicationConfigurationProperty — PascalCase dict keys are silently
            # dropped by CDK's jsii layer. Typed objects fail loudly on unknown
            # kwargs." (spec 2026-06-08-cms-flink-cfn-config-keys-fix § Constraints).
            application_configuration=kinesisanalytics.CfnApplication.ApplicationConfigurationProperty(
                application_code_configuration=kinesisanalytics.CfnApplication.ApplicationCodeConfigurationProperty(
                    code_content=kinesisanalytics.CfnApplication.CodeContentProperty(
                        s3_content_location=kinesisanalytics.CfnApplication.S3ContentLocationProperty(
                            bucket_arn=Fn.join("", ["arn:aws:s3:::", flink_jar_bucket]),
                            file_key=flink_jar_key,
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
                    parallelism_configuration=kinesisanalytics.CfnApplication.ParallelismConfigurationProperty(
                        configuration_type="CUSTOM",
                        parallelism=1,
                        parallelism_per_kpu=1,
                    ),
                ),
                environment_properties=kinesisanalytics.CfnApplication.EnvironmentPropertiesProperty(
                    property_groups=[kinesisanalytics.CfnApplication.PropertyGroupProperty(
                        property_group_id="consumer.config.0",
                        property_map={
                            "PROCESSOR_TYPE": "CampaignSyncProcessor",
                            "bootstrap.servers": iam_bootstrap,
                            "security.protocol": "SASL_SSL",
                            "sasl.mechanism": "AWS_MSK_IAM",
                            "sasl.jaas.config": "software.amazon.msk.auth.iam.IAMLoginModule required;",
                            "sasl.client.callback.handler.class": "software.amazon.msk.auth.iam.IAMClientCallbackHandler",
                            "group.id": f"cms-{stage}-campaign-sync-processor",
                            "auto.offset.reset": "latest",
                            "aws.region": self.region,
                            "input.topic": "fw-checkin",
                            "topic.prefix": "cms/fleetwise/",
                            "decoder.table": f"cms-{stage}-decoder-manifest",
                            "campaigns.table": f"cms-{stage}-campaigns",
                            "fwe.config.bucket": flink_jar_bucket,
                            "campaign.bucket": f"cms-{stage}-transform-manifests-{self.region}-{self.account}",
                            "iot.endpoint": iot_ats_endpoint,
                            "REDIS_ENDPOINT": Fn.import_value(f"{msk_stack}-redis-endpoint"),
                            # T3.4: campaign-status and model-manifest table names for
                            # CampaignSyncProcessor (Java VehicleModelLoader + status writes).
                            "VEHICLE_CAMPAIGN_STATUS_TABLE": f"cms-{stage}-vehicle-campaign-status",
                            "MODEL_MANIFEST_TABLE": f"cms-{stage}-model-manifest",
                            # ── LKS runtime properties ─────────────────────
                            # lks.sync.enabled comes from deployment/config/<stage>.env
                            # (LKS_SYNC_ENABLED, in that file's AWS_REGION only);
                            # "false" when not stored.
                            "lks.sync.enabled": lks_sync_enabled,
                            "lks.templates.table": f"cms-{stage}-state-templates",
                            "lks.vehicle.state.table": f"cms-{stage}-lks-vehicle-state",
                            # T5.1b: agent feature flags and byte-caps from fwe_agent.yaml
                            **_agent_feature_properties(
                                os.path.join(os.path.dirname(__file__), "..", "config", "fwe_agent.yaml")
                            ),
                            # T8.3: per-signal sample buffer cap from fwe_collection_profiles.yaml
                            **_collection_profile_properties(
                                os.path.join(os.path.dirname(__file__), "..", "config", "fwe_collection_profiles.yaml")
                            ),
                        },
                    )],
                ),
                vpc_configurations=[kinesisanalytics.CfnApplication.VpcConfigurationProperty(
                    subnet_ids=msk_subnet_ids,
                    security_group_ids=[msk_sg_id],
                )],
            ),
        )

        # CloudWatch logging for CampaignSyncProcessor
        kinesisanalytics.CfnApplicationCloudWatchLoggingOption(
            self, "CampaignSyncLogging",
            application_name=campaign_sync_app.ref,
            cloud_watch_logging_option=kinesisanalytics.CfnApplicationCloudWatchLoggingOption.CloudWatchLoggingOptionProperty(
                log_stream_arn=f"arn:aws:logs:{self.region}:{self.account}:log-group:{sync_log_group.log_group_name}:log-stream:flink-log-stream"
            )
        )

        # ── WS2: DecoderManifestFetchFailed alarm ─────────────────────────
        # Java CampaignSyncProcessor logs the token `DecoderManifestFetchFailed` at
        # ERROR level when getManifestBinary() returns null or throws. A MetricFilter
        # turns that log token into a custom metric so we get a page instead of silent
        # telemetry darkness (root cause of the 2026-06-18 staging outage).
        manifest_metric_filter = logs.MetricFilter(
            self, "DecoderManifestFetchFailedFilter",
            log_group=sync_log_group,
            filter_pattern=logs.FilterPattern.literal("DecoderManifestFetchFailed"),
            metric_namespace="CMS/FWE",
            metric_name="DecoderManifestFetchFailed",
            metric_value="1",
            default_value=0,
        )

        # The alarm publishes to the flink stack's `cms-<stage>-flink-alarms` topic (customer-managed
        # key that CloudWatch can use; FLINK_ALARM_EMAIL subscribed there). Referenced by an ARN built
        # from the literal name, never by passing the construct through app.py: a construct reference
        # would make cms-<stage>-fleetwise depend on cms-<stage>-flink (spec
        # 2026-12-07-retire-cms-fleet-model D15).
        manifest_alarm_topic = sns.Topic.from_topic_arn(
            self, "FlinkAlarmsTopicRef",
            f"arn:aws:sns:{self.region}:{self.account}:cms-{stage}-flink-alarms",
        )

        manifest_alarm = cloudwatch.Alarm(
            self, "DecoderManifestFetchFailedAlarm",
            alarm_name=f"cms-{stage}-flink-campaign-sync-decoder-manifest-fetch-failed",
            alarm_description=(
                "CampaignSyncProcessor could not resolve a decoder manifest for a car: "
                "its model has no ACTIVE row, no published pointer, or the pointer's object "
                "is missing or mismatched (a broken build). The car is skipped and stops "
                "syncing until its model resolves. Check the car's model and the model's pointer."
            ),
            metric=cloudwatch.Metric(
                namespace="CMS/FWE",
                metric_name="DecoderManifestFetchFailed",
                statistic="Sum",
                period=Duration.minutes(5),
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        manifest_alarm.add_alarm_action(cw_actions.SnsAction(manifest_alarm_topic))

        # campaign_sync_app inherits the flink-stack ordering via CFN cross-stack
        # references (flink_jar_bucket / flink_jar_key Fn.import_value).
        # No explicit node.add_dependency needed.

        # The campaign-sync app runs the key and object version its pins entry names (spec 2026-12-21-flink-code-pins).
        # Its role is the Flink stack's execution role, which reads every object version in the JAR bucket.
        self.pinned_apps = flink_code_pins.apply(self, self._code_pins)

        # ── Outputs ───────────────────────────────────────────────────────
        CfnOutput(self, "FWTelemetryRuleName", value=fw_telemetry_rule.ref,
                  export_name=f"{construct_id}-fw-telemetry-rule")
        CfnOutput(self, "FWCheckinRuleName", value=fw_checkin_rule.ref,
                  export_name=f"{construct_id}-fw-checkin-rule")
        CfnOutput(self, "IoTDataVpceId", value=iot_data_vpce.ref,
                  export_name=f"{construct_id}-iot-data-vpce-id")
        CfnOutput(self, "IoTATSEndpoint", value=iot_ats_endpoint,
                  export_name=f"{construct_id}-iot-ats-endpoint")
        CfnOutput(self, "CampaignSyncAppName", value=campaign_sync_app.ref,
                  export_name=f"{construct_id}-campaign-sync-app")

        # Platform contract keys (spec 2026-12-17-platform-core-modules, Design § 1).
        _platform_keys.write_platform_keys(self, stage, "fleetwise", {"iot/ats-endpoint": iot_ats_endpoint})
