# Guidance for Connected Mobility on AWS

This Guidance is a set of AWS CDK modules for building fleet management, telematics and connected
vehicle applications on AWS. It takes vehicle data in, processes it as it streams, stores it, and shows
it in a fleet web console and a Connected Services portal for the carmaker.

**Cars connect with the FleetWise Edge agent.** Each vehicle runs the open-source
[AWS IoT FleetWise Edge Agent](https://github.com/aws/aws-iot-fleetwise-edge) ("FleetWise Edge" or "FWE"
in this repository), which reads the car's CAN bus, collects the signals that cloud-side campaigns ask
for, and uploads them through AWS IoT Core. This is the default way to build on this Guidance. CMS builds
the agent from source (`services/simulation/Dockerfile.fwe`) and does not use the AWS IoT FleetWise
managed service.

> **Migrating from AWS IoT FleetWise?** AWS's IoT FleetWise
> [availability-change notice](https://docs.aws.amazon.com/iot-fleetwise/latest/developerguide/iotfleetwise-availability-change.html)
> names this Guidance as the way to build equivalent capabilities. CMS supports the edge features of the
> FleetWise Edge Agent v1.3.5 except vision system data, Python custom functions, and features that need
> AWS IoT Jobs, Device Shadow or Greengrass. 14 of FleetWise's 16 concepts are native (2 of them opt-in);
> data destinations work differently, and vision system data isn't covered. Campaign start and expiry
> times and Python custom functions are planned. See
> [`docs/migrating-from-fleetwise.md` § What CMS supports](./docs/migrating-from-fleetwise.md#what-cms-supports)
> for how CMS meets each need it handles differently, and the concept map.

## Table of Contents

1. [Overview](#overview)
    - [Architecture](#architecture)
    - [What you can do](#what-you-can-do)
    - [Cost](#cost)
2. [Prerequisites](#prerequisites)
3. [Deployment Steps](#deployment-steps)
4. [Deployment Validation](#deployment-validation)
5. [Running the Guidance](#running-the-guidance)
6. [Next Steps](#next-steps)
7. [Cleanup](#cleanup)
8. [FAQ, known issues, additional considerations, and limitations](#faq-known-issues-additional-considerations-and-limitations)
9. [Notices](#notices)
10. [Authors](#authors)

## Overview

Connected vehicle platforms need many parts to work together: device connections, streaming data,
fleet tools, safety and maintenance logic. This Guidance gives you those parts, tested together, so
you can start from a working platform and change it to fit your fleet. It also includes a fleet
simulator, so you can try everything without real vehicles.

**How data reaches the platform.** FleetWise Edge is the main path. Campaigns, defined in the cloud,
tell each car's agent which signals to collect, how often, and under what conditions; you change
them without changing code or restarting the agent. Each vehicle model has its own decoder manifest,
which tells the agent how to read that model's CAN signals. Details:
[`docs/features.md` § Dynamic Data Collection with FleetWise Edge](./docs/features.md#dynamic-data-collection-with-fleetwise-edge).

Two other inputs exist for cases the agent doesn't cover. Devices that can't run the agent can publish
JSON telemetry straight to AWS IoT Core ("MQTT Direct",
[`services/simulation/README.md` § MQTT Direct](./services/simulation/README.md#mqtt-direct)), and a
carmaker's cloud feed can come in through a connector ([`services/connectors/`](./services/connectors/README.md)).
Both join the same processing pipeline.

**Dealer-side work** (service lane, warranty, parts) lives in a companion accelerator, Guidance for
Dealer Management System on AWS. This Guidance covers fleet operators, carmakers and vehicle owners.
<!-- verify: the DMS accelerator has no public mirror yet — do NOT add a repository link until one exists; both aws-samples and aws-solutions-library-samples returned 404 on 2026-09-02. -->

### Architecture

![Architecture Diagram](/documentation/architecture-overview.png)

1. **Vehicle connection**: each vehicle's FleetWise Edge agent connects to AWS IoT Core over MQTT with
   its own X.509 certificate. The certificate's policy only lets it use that vehicle's own client IDs
   and topics.
2. **Campaigns**: when an agent checks in, a Flink application (the campaign sync processor) looks up
   the campaigns assigned to that car and sends the agent its decoder manifest and collection schemes.
3. **Ingestion**: the agent's uploads flow through Amazon MSK (Kafka). A Flink application decodes them
   and maps signal IDs to signal names.
4. **Processing**: Amazon Managed Service for Apache Flink turns the stream into trips, safety events,
   maintenance alerts and critical events.
5. **Storage**: results go to Amazon DynamoDB. Amazon ElastiCache for Redis holds each vehicle's
   latest signal values for fast lookups and the live map.
6. **Location**: Amazon Location Service provides maps, geocoding and routes.
7. **Web apps**: the fleet console and the Connected Services portal are React apps served through
   Amazon CloudFront, signed in through Amazon Cognito, and backed by Amazon API Gateway and AWS Lambda.
8. **Simulation**: a fleet simulator runs the FleetWise Edge agent for each simulated car on Amazon ECS
   and writes realistic CAN traffic to it, so the whole path runs without hardware.
9. **Assistant (optional)**: the console's chat panel can call the paired Agentic Vehicle Experience
   guidance, which runs its agents on Amazon Bedrock AgentCore.

A longer, more technical walk-through is in [`docs/features.md` § Architecture Flow](./docs/features.md#architecture-flow).

### What you can do

Each item is one feature. Follow the link for how it works and how to set it up.

- **Collect vehicle data with campaigns**: time-based and condition-based campaigns, per-model decoder
  manifests, store-and-forward, OBD-II, UDS fault-code reads and SOME/IP. See
  [`docs/migrating-from-fleetwise.md`](./docs/migrating-from-fleetwise.md) and
  [`docs/features.md`](./docs/features.md#dynamic-data-collection-with-fleetwise-edge).
- **Watch the fleet live**: a map, vehicle list and vehicle pages with trips, safety events, faults,
  service history and connection status. See [`docs/architecture/vehicle-detail.md`](./docs/architecture/vehicle-detail.md).
- **Diagnose a vehicle remotely**: read and clear fault codes, read freeze frames and ECU versions, and
  run self-test routines, using the ASAM SOVD data model over MQTT. A fleet operator can hand the session
  to a dealer technician. See [`docs/SOVD_ON_MQTT_DESIGN_PATTERN.md`](./docs/SOVD_ON_MQTT_DESIGN_PATTERN.md)
  and [`docs/features.md` § Vehicle Diagnostic Triage](./docs/features.md#vehicle-diagnostic-triage).
- **Send remote commands**: lock and unlock, remote start, find vehicle and cabin pre-conditioning from
  the console. See [`docs/features.md` § Fleet-Operator Remote Commands](./docs/features.md#fleet-operator-remote-commands).
- **Get critical-event alerts**: rules that watch signals over time (for example a tire losing pressure
  fast, an engine overheating or a crash) and raise an alert only when the data supports it. Events that
  need fast samples (tire blowout, severe wheel vibration, an engine stall while moving) use a FleetWise
  Edge campaign on the car that uploads samples for the cloud rule to check. Rules ship turned off; see
  [`docs/DEPLOYMENT.md` § Critical events](./docs/DEPLOYMENT.md#critical-events) to turn them on and
  [`docs/architecture/critical-events-engine.md`](./docs/architecture/critical-events-engine.md) for how
  they work.
- **Draw geofences**: circles and polygons on the Fleet Map, for a fleet or one car, with alerts on
  entering, leaving, staying too long or speeding inside, not arriving by a set time (one car's fence), plus an
  alert when a car moves with the ignition off.
  See [`docs/features.md` § Geofences](./docs/features.md#geofences).
- **Run the Connected Services portal**: the carmaker's view of the signal catalog, vehicle models, ECUs,
  decoder manifests, campaigns and simulation. See [`docs/cs-portal-data-model-surfaces.md`](./docs/cs-portal-data-model-surfaces.md).
- **See the Command Center**: the portal's start page, with one tile each for safety, OTA, connectivity,
  data collection, quality, recalls, warranty and more. See [`docs/architecture/command-center.md`](./docs/architecture/command-center.md).
- **Manage software updates (OTA)**: release bundles and campaigns from the portal. See
  [`docs/architecture/ota-release-candidate-event.md`](./docs/architecture/ota-release-candidate-event.md).
- **Analyze fleet cost and lifecycle (Fleet Intelligence)**: cost per mile, energy, lifecycle,
  preventive maintenance, recalls and warranty, rebalancing for rental fleets, and an Action Queue of
  recommendations an operator approves. Needs the paired Automotive Data Platform guidance. See
  [`services/fleet_intelligence/README.md`](./services/fleet_intelligence/README.md) and
  [`docs/features.md` § Fleet Intelligence](./docs/features.md#fleet-intelligence--cost--lifecycle-analysis).
- **Share history with the Automotive Data Platform**: CMS's trips, safety events, faults, service and
  charging records can flow to the paired data platform. See [`docs/features.md` § CMS → ADP history](./docs/features.md#cms--adp-history-stage-2).
- **Keep vehicle values consistent**: one daily snapshot gives every screen the same odometer, battery,
  tire and service values. See [`docs/features.md` § Vehicle values](./docs/features.md#vehicle-values-starting-facts-the-daily-snapshot-and-the-source-line).
- **Store every sample (optional)**: an Apache Iceberg lake keeps every FleetWise Edge sample with the
  time the car measured it. See [docs/deployment-reference.md § FWE sample lake](./docs/deployment-reference.md#fwe-sample-lake-optional).
- **Owner app**: the Meridian Motors iOS sample app (alerts, controls, voice assistant, and a Buy tab for
  shopping, configuring and tracking a new car). See [`clients/ios/README.md`](./clients/ios/README.md) and
  [`docs/features.md` § Buy Tab](./docs/features.md#buy-tab-discover--configure-vehicle-journey).
- **Normalize data from several carmakers**: one data model for a mixed fleet. One vendor source is
  built; the seams for a second are in place. See [`docs/oem-telemetry-normalization-design.md`](./docs/oem-telemetry-normalization-design.md).

Upgrading an existing deployment to v0.6.0 (VSS 6.1 signal names): [`docs/upgrading-to-v0.6.0.md`](./docs/upgrading-to-v0.6.0.md).
The [Implementation Guide](https://aws.amazon.com/solutions/guidance/connected-mobility-on-aws/) covers
each feature in more depth.

### Cost

_You are responsible for the cost of the AWS services used while running this Guidance. We recommend
creating a [Budget](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-managing-costs.html)
through [AWS Cost Explorer](https://aws.amazon.com/aws-cost-management/aws-cost-explorer/) to help manage
costs. Prices are subject to change. For full details, refer to the pricing webpage for each AWS service
used in this Guidance._

### Sample Cost Table

_This table covers a deployment from `make deploy-all` with all 10 Managed Apache Flink applications
running. Costs are monthly at us-east-1 (N. Virginia) on-demand list prices from the AWS Price List API,
read December 2026, at 730 hours a month. Regional pricing varies; re-check against the
[AWS pricing pages](https://aws.amazon.com/pricing/) for your Region before you commit._

Each vehicle is assumed to send one message every 15 seconds while driving, 2 hours a day (14,400
messages a month, about 2 KB each), with Kafka's default 7-day retention. The Implementation Guide's
_Plan your deployment_ § Cost gives every assumption, the scaling triggers and the price of each resize
step.<!-- verify: the Implementation Guide's cost model derives the same figures; each row's own verify comment re-derives it from this repo and the Price List API -->

| AWS Service | Dimensions | 1K vehicles | 10K vehicles |
| ----------- | ---------- | :---------: | :----------: |
| Managed Apache Flink | 10 apps, 22 KPU total (12 running + 10 orchestration; trip-processor at parallelism 3, all others parallelism 1) running 24/7 + storage <!-- verify: grep -c 'kinesisanalytics.CfnApplication(' deployment/stacks/flink_stack.py deployment/stacks/fwe_telemetry_stack.py; deployment/scripts/tests/test_flink_app_count_rollup.py re-derives apps + KPU from those two source files. Cost: 22 x $0.11/KPU-hour x 730 h + 12 running KPU x 50 GB x $0.10/GB-month (aws pricing get-products --service-code AmazonKinesisAnalytics, USE1-KPU-Hour-Java and USE1-RunningApplicationStorage, checked 2026-12-18) = 1,766.60 + 60.00 -> 1,827 --> | $1,827 | $1,827 |
| Amazon MSK | 2× kafka.m5.large, 100 GB storage each; at 10K vehicles, 1,370 GB more storage <!-- verify: grep -n 'number_of_broker_nodes=\|instance_type="kafka\|volume_size = ' deployment/stacks/msk_stack.py. Cost: 2 x $0.21/h x 730 h + 200 GB x $0.10/GB-month (USE1-Kafka.m5.large, USE1-Kafka.Storage.GP2, checked 2026-12-18) = 306.60 + 20.00 -> 327. Each vehicle keeps about 94 MB on the brokers (14,400 x 2 KB x 7/30 days x 2 replicas x 7 topics: raw, preprocessed, and the processed, trips, safety, maintenance and per-fleet topics EventDrivenTelemetryProcessor writes), so 10K vehicles hold 940 GB; provisioned at 60% fill that is 1,568 GB: +1,368 GB x $0.10 = 137 -> 463 --> | $327 | $463 |
| ElastiCache for Redis | 2× cache.r6g.large (primary and replica, Multi-AZ) <!-- verify: grep -n 'cache_node_type=\|num_cache_clusters=' deployment/stacks/msk_stack.py. Cost: 2 x $0.206/h x 730 h (NodeUsage:cache.r6g.large Redis, us-east-1, checked 2026-12-18) = 300.76 -> 301 --> | $301 | $301 |
| Amazon VPC | 1 NAT gateway and its public IPv4 address; 1 interface endpoint (IoT data plane) in 1 AZ <!-- verify: grep -n 'nat_gateways=' deployment/stacks/msk_stack.py; grep -n 'IoTDataVpcEndpoint' -A6 deployment/stacks/fwe_telemetry_stack.py. Cost: ($0.045 + $0.005) x 730 + $0.01 x 730 = 36.50 + 7.30 -> 44 --> | $44 | $44 |
| Amazon CloudWatch | About 92 alarms, plus custom metrics and logs (estimate) <!-- verify: count AWS::CloudWatch::Alarm in cdk.out/*.template.json after a synth (92 on 2026-12-17). Cost: 92 x $0.10 + about $20 for custom metrics and logs = 29.20 --> | $29 | $29 |
| Amazon EC2 | 1 t4g.medium FleetWise Edge simulation host (min capacity 1) and its 30 GB volume <!-- verify: grep -n 'FweASG' -A12 deployment/stacks/simulation_stack.py. Cost: $0.0336/h x 730 + 30 GB x $0.08 = 24.53 + 2.40 -> 27 --> | $27 | $27 |
| AWS IoT Core | Messages, one rule with two actions (Kafka, S3 backup) per message, FleetWise Edge check-ins, connection minutes <!-- verify: grep -n 'kafka=\|s3=' deployment/stacks/fwe_telemetry_stack.py deployment/stacks/telemetry_integration_stack.py. Per vehicle 14,400 x ($1.00 + $0.15 + 2 x $0.15)/M + 7,200 check-ins (every 30 s, collectionSchemeManagementCheckinIntervalMs in services/simulation/fwe_config/static-config.json, 2 h a day; an agent connected all month checks in 86,400 times, about $0.11/vehicle) x ($1.00 + $0.15 + $0.15)/M + 43,200 min x $0.08/M = 0.0337; x 1,000 = 34, x 10,000 = 337. Vehicles on the Basic Ingest topic skip the $1.00/M for telemetry --> | $34 | $337 |
| Amazon S3 | Telemetry backup: the IoT rule writes each message as its own object to `cms-{stage}-telemetry-backup-*`, whose raw-telemetry prefixes expire after 90 days (storage levels off at about 87 MB per vehicle, not in the total; objects are about 2 KB each, so they expire rather than move to a cheaper storage class) <!-- verify: grep -n 'TELEMETRY_BACKUP_RETENTION_DAYS =' deployment/stacks/telemetry_integration_stack.py; 29 MB a month x 3 months = 87 MB. Cost: 14,400 PUTs x $0.005/1,000 = 0.072 per vehicle; x 1,000 = 72, x 10,000 = 720 --> | $72 | $720 |
| Amazon DynamoDB | On-demand, about 1.4 write units per message (staging ratio) <!-- verify: 14,400 x 1.4 x $0.625/M = 0.0126 per vehicle; x 1,000 = 13, x 10,000 = 126 --> | $13 | $126 |
| CloudFront, API Gateway, Lambda, Location Service, S3, Cognito | A few dozen portal users (estimate; grows with users, not vehicles) | $20 | $20 |
| AWS WAF | 2 web ACLs (CloudFront, Cognito user pool) with 9 rules <!-- verify: grep -n 'rule_name=\|rate.*_rule,' deployment/stacks/waf_stack.py deployment/stacks/cognito_pool_waf.py. Cost: 2 x $5 + 9 x $1 = 19 --> | $19 | $19 |
| AWS Fargate | WebSocket fan-out task, always on (0.25 vCPU, 0.5 GB) <!-- verify: grep -n 'cpu=\|memory_limit_mib=\|desired_count=' deployment/stacks/ws_fanout_stack.py. Cost: (0.25 x $0.04048 + 0.5 x $0.004445) x 730 = 9.01 --> | $9 | $9 |
| AWS KMS and Secrets Manager | 5 customer managed keys, 2 secrets <!-- verify: grep -n 'kms.Key(' deployment/stacks/{flink,msk,simulation,ui}_stack.py; grep -n 'secretsmanager.Secret(' deployment/stacks/{msk,ui}_stack.py. Cost: 5 x $1 + 2 x $0.40 = 5.80 --> | $6 | $6 |
| **Total** | | **~$2,726** | **~$3,927** |<!-- verify: sum of the unrounded rows; fixed 2,607.70 + per-vehicle 0.1183 x fleet + broker storage beyond 200 GB at 60% fill. Replaces the 2026-12-15 table ($2,985 / $4,141 for 1K / 5K), whose DynamoDB, IoT Core, Fargate and VPC rows had no derivation. -->
| FWE sample lake (optional, `DEPLOY_FWE_LAKE=true` and `DEPLOY_FWE_LAKE_WRITER=true`; not in the total) | Writer app at 1 KPU + 1 orchestration KPU running 24/7 plus running storage, and 2 KMS keys; S3, Glue optimizers, Athena and the daily retention job are small and grow with retained samples | +$168 | +$168 |<!-- verify: grep -n 'parallelism=' deployment/stacks/fwe_lake_writer.py; 2 x 0.11 x 730 + 50 x 0.10 + 2 x $1 = 167.60 -->
| OTA stack (`cms-{stage}-ota`, deployed on its own by `make deploy-ota`, not by `make deploy-all`; not in the total) | 2 always-on Flink apps at parallelism 1 (4 KPU) plus running storage, 4 KMS keys and 1 secret; its Lambdas, tables, IoT rules and CloudTrail trail are not itemised | +$336 | +$336 |<!-- verify: grep -n '_flink_app(' deployment/stacks/ota_stack.py (two calls, parallelism=1); 4 x 0.11 x 730 + 2 x 50 x 0.10 + 4 x $1 + $0.40 = 335.60; issues/2026-12-13-flink-rollup-misses-ota-apps -->
| OEM1 connector (optional, `make deploy-connector`; not in the total) | 1 Fargate task (0.5 vCPU, 1 GB), always on | +$18 | +$18 |<!-- verify: grep -n 'cpu=\|memory_limit_mib=' deployment/stacks/connector_stack.py; (0.5 x $0.04048 + 1 x $0.004445) x 730 = 18.02 -->
| Simulated vehicles (not in the total) | One Secrets Manager secret per simulated vehicle's IoT certificate and key. Real vehicles keep their key on the device | +$0.40 each | +$0.40 each |

Rows are rounded to the dollar; the totals come from the unrounded figures.

### Cost Scaling Guidance

- **Fixed costs (about $2,610/mo)**: the Flink applications, MSK brokers, Redis nodes, NAT gateway, the
  FleetWise Edge simulation host and the fan-out task run all the time, whatever the fleet size. That is
  about 96% of the cost for 1,000 vehicles and 66% for 10,000.<!-- verify: 2,607.70 / 2,725.99 = 95.7%; 2,607.70 / 3,927.46 = 66.4% -->
- **Variable costs (grow with the fleet)**: S3 PUTs for the telemetry backup ($5 per million messages),
  IoT Core (about $1.45 per million messages with one rule and two actions, plus FleetWise Edge check-ins)
  and DynamoDB on-demand writes, about $0.12 per vehicle per month together, plus MSK broker storage at about $0.016 per vehicle
  above about 1,300 vehicles.
- **Scaling**: the default sizing has not been load-tested to a stated fleet size. Raise a Flink app's
  parallelism when its consumer lag keeps growing (about $85/mo per KPU), add MSK storage at 60% disk use
  (about 1,300 vehicles on the default 200 GB; $10/mo per 100 GB) and add brokers when broker CPU stays above 60% (about $163/mo each).
- **Per-vehicle cost**: about **$2.73** per vehicle per month at 1,000 vehicles and **$0.39** at 10,000.<!-- verify: 2,726 / 1,000 and 3,927 / 10,000 from the Total row -->
- **Smaller fleets**: the Implementation Guide's _Plan your deployment_ § Cost describes a lower-cost
  design (one Flink application, no per-message S3 backup, Basic Ingest for telemetry, which FleetWise
  Edge supports only with an agent change, and 24-hour Kafka retention) that
  this repository doesn't ship: about $1,650/mo for 20,000 vehicles.
- **Not itemised above** (each small or not yet measured): simulation observability (about $3/mo), the
  demo history feeds (the live tier and the daily top-up, which a customer deployment does not carry),
  the daily vehicle snapshot (about $0.70/mo where deployed), and the Command Center (not measured; its
  vehicles table scan grows with the fleet). The derivations are in
  [`docs/features.md` § Cost items not itemised](./docs/features.md#cost-items-not-itemised).

<!--
COST TABLE MAINTENANCE — READ BEFORE EDITING

Two figures in this section are derived from `deployment/stacks/flink_stack.py`
and drift silently as Flink apps are added/removed or `parallelism=` overrides
change. Re-verify both from source before editing the table or the disclaimer:

  1. Flink app count (currently 10: 9 in flink_stack.py plus the FleetWise
     campaign-sync processor in fwe_telemetry_stack.py). Verify with:
       grep -c 'kinesisanalytics\.CfnApplication(' deployment/stacks/flink_stack.py deployment/stacks/fwe_telemetry_stack.py
     The optional FWE sample lake writer is defined in deployment/stacks/fwe_lake_writer.py
     and costed on its own line ("FWE sample lake"), not in the Flink row. The OTA
     stack's two apps (ota_stack.py, one helper called twice) are costed on the "OTA
     stack" line; issues/2026-12-13-flink-rollup-misses-ota-apps tracks the rollup test.

  2. KPU sum (currently 22 KPU total; verify: grep -n 'parallelism=' deployment/stacks/flink_stack.py). Compute as:
       (sum of `parallelism` values across all apps) + (1 orchestration KPU per app)
     Non-default `parallelism=` values:
       - trip-processor: parallelism=3 (spec `2026-06-17-oem1-event-driven-pipeline-scale`)
       - all other 9 apps: parallelism=1 (default in `create_flink_app_config`)
     Grep every explicit override with:
       grep -n 'parallelism=' deployment/stacks/flink_stack.py

If either number changes, update BOTH the Flink Dimensions cell AND the
"all 10 Managed Apache Flink applications" phrase above, and the Service limits
line, in the same edit. The Implementation Guide's Plan your deployment § Cost
carries the same figures (from its cost model); change both together. Prior drift context: issues/2026-09-01-readme-cost-table-v0.2.x/.
-->

## Prerequisites

### Operating System

These deployment instructions work best on **Amazon Linux 2023 AMI** or recent macOS. Other operating
systems may need extra steps.

**Required packages:**
- Node.js 18.x or later (Node.js 20+ recommended for Vite 5)
- Python 3.12 or later (the deploy venv `deployment/.venv` needs 3.10 or later; the end-to-end test venv needs 3.12)
- Java 11 (for the Flink stream processor JAR build) — `OpenJDK 11` or Amazon Corretto 11
- Maven 3.6+ (for Flink build)
- AWS CLI v2
- AWS CDK v2.100.0 or later
- Yarn 4 — managed automatically by Corepack (see step below)
- Docker (optional; required only for custom simulation image builds via `SIM_IMAGE_MODE=asset` or `make publish-public-ecr`)

**Installation commands for Amazon Linux 2023:**
```bash
# Install Node.js
sudo dnf install -y nodejs npm

# Install Python 3.12 and pip (Amazon Linux 2023's python3 is 3.9, too old for the deploy venv)
sudo dnf install -y python3.12 python3.12-pip
# Then build the deploy venv with it: cd deployment && make install PYTHON=python3.12
# and give the end-to-end tests the same interpreter: export E2E_PYTHON=python3.12

# Install Java 11 (for Flink build)
sudo dnf install -y java-11-amazon-corretto-devel maven

# Install AWS CLI v2
curl "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip" -o "awscliv2.zip"
unzip awscliv2.zip
sudo ./aws/install

# Install the AWS CDK CLI at the version the deploy targets check (deployment/cdk-cli-version.txt)
npm install -g aws-cdk@2.1126.0

# Enable Corepack (manages the project's pinned Yarn 4)
corepack enable
corepack prepare yarn@4.6.0 --activate
```

For macOS:
```bash
brew install node python@3.12 openjdk@11 maven awscli
npm install -g aws-cdk@2.1126.0   # deployment/cdk-cli-version.txt
corepack enable && corepack prepare yarn@4.6.0 --activate
```

### Third-party tools
- **Git** - For cloning the repository
- **Make** - For running deployment scripts

### AWS account requirements
- **AWS Account** with permissions to create IAM roles, VPCs and the AWS services listed above
- **AWS CLI configured** with credentials that have administrative permissions
- **Enough service quotas** for the services used (see Service limits below)

### AWS CDK

This Guidance uses AWS CDK. If you are using AWS CDK for the first time, bootstrap your account and Region:

```bash
cdk bootstrap aws://ACCOUNT-NUMBER/REGION
```

Replace `ACCOUNT-NUMBER` with your AWS account ID and `REGION` with your deployment Region.

### Service limits

The default quotas cover a standard deployment. Check these before you deploy:
- **Amazon Managed Service for Apache Flink**: up to 100 applications per Region and 64 KPU per application
  by default. This Guidance runs 10 applications (9 in `cms-{stage}-flink`, including the critical-event
  engine, and the FleetWise stack's campaign-sync processor), 11 with the optional FWE sample lake writer
  and 2 more with the OTA stack. The largest uses 4 KPU. <!-- verify: grep -c 'kinesisanalytics\.CfnApplication(' deployment/stacks/flink_stack.py deployment/stacks/fwe_telemetry_stack.py deployment/stacks/fwe_lake_writer.py   # 9 + 1 + 1 lake writer. OTA: grep -n '_flink_app(' deployment/stacks/ota_stack.py, one CfnApplication( helper called twice (OtaSyncApp, OtaStatusApp); issues/2026-12-13-flink-rollup-misses-ota-apps. Largest: trip-processor parallelism=3 + 1 orchestration KPU. Quotas: https://docs.aws.amazon.com/managed-flink/latest/java/limits.html (checked 2026-12-15) -->
- **Amazon MSK**: one cluster with 2 brokers (the default allows 30 brokers per cluster).
- **AWS IoT Core**: one IoT thing and certificate per vehicle.

To request increases, use the [AWS Service Quotas console](https://console.aws.amazon.com/servicequotas/).

### Supported Regions

This Guidance supports these AWS Regions:
- US East (N. Virginia) - us-east-1
- US West (Oregon) - us-west-2
- Europe (Ireland) - eu-west-1
- Asia Pacific (Tokyo) - ap-northeast-1

Globally named resources (S3 buckets, CloudFront aliases, IAM role names) carry the Region in their
names, checked against all 34 commercial AWS Regions. Tokyo (`ap-northeast-1`) has been deployed end to
end with the clean-deploy test harness. See [`docs/DEPLOYMENT.md`](./docs/DEPLOYMENT.md) for deploying to
another Region.

## Deployment Steps

The steps below work for any stage name; the examples use `staging` in `us-west-2`.

### Build Prerequisites (Read First)

Two build artifacts must exist before you run individual `cdk deploy <stack>` commands. The `make deploy-all`
target and the phased targets (`make phase4`) build them for you.

1. **Flink JAR** — the stream processor. Build with:
   ```bash
   cd modules/flink
   JAVA_HOME=/path/to/jdk-11 ./build.sh
   ```
   Produces `modules/flink/target/cms-telemetry-processor-1.0.0.jar` (~35 MB). Requires Java 11 + Maven.

2. **UI build** — the React + Vite frontend:
   ```bash
   cd deployment
   make build-ui DEPLOYMENT_STAGE=staging
   ```
   Produces `modules/cms_ui/source/frontend/build/`. Requires Node.js 18+ and Yarn 4 (Corepack, see
   [Prerequisites](#operating-system)).

### Option 1: Automated Deployment with Makefile (Recommended)

1. Clone the repository:
   ```bash
   git clone https://github.com/aws-solutions-library-samples/guidance-for-connected-mobility-on-aws.git
   cd guidance-for-connected-mobility-on-aws/deployment
   ```

2. Install dependencies (creates a Python venv and installs CDK and dependencies) and bootstrap CDK:
   ```bash
   make install
   make bootstrap AWS_REGION=us-west-2  # one-time per account/region
   ```

3. Choose the web console address. `deployment/app.py` lists the `staging` and `prod` stage names in
   `UI_CUSTOM_DOMAIN_BY_STAGE`, and synth stops in a listed stage's home Region unless a custom domain
   and certificate are supplied. To use the default `*.cloudfront.net` address, empty the map:
   ```python
   UI_CUSTOM_DOMAIN_BY_STAGE = {}
   ```
   To use your own domain instead, put it and its ACM certificate (in us-east-1) in
   `deployment/config/<stage>.env`, which the `make` targets read:
   ```bash
   UI_CUSTOM_DOMAIN=<your-domain>
   UI_CUSTOM_DOMAIN_CERT_ARN=<acm-certificate-arn>
   ```

4. See the available targets:
   ```bash
   make help
   ```

5. Deploy everything:
   ```bash
   make deploy-all DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
   ```

   `deploy-all` runs these phase groups in order:
   - **phase-foundation** — msk, storage, iot, ui, campaign-status, data-processing, Fleet Intelligence analytics, telemetry-integration
   - **phase-streaming** — flink + fleetwise (order matters)
   - **phase-seeds** — signal/event catalog + fleet enrollment + vehicle models + fleetwise decoder and campaign templates
   - **phase-services** — simulation, commands, ws-fanout
   - Plus eval-user setup, runtime-config regeneration and demo-persona seeding (internal checkouts only; a
    copy from GitHub skips it)

   You can also deploy single parts (the full list and their order are in [`docs/DEPLOYMENT.md`](./docs/DEPLOYMENT.md)):
   ```bash
   make phase3           # VPC + MSK + Redis (deploys before phase1 in phase-foundation)
   make phase1           # IoT, Storage, UI, Lambda, Cognito, S3
   make data-processing  # Signal catalog + transform manifests (this stack only; needs phase1's UI stack)
   make phase3b          # Telemetry integration (IoT → MSK rule + VPC destination)
   make phase4           # Flink stream processing (builds Flink JAR + deploys flink stack)
   make phase5           # Flink JAR rotation only (property maps now sourced from CDK)
   make deploy-flink-fast # ⚡ Fast Flink redeploy (~7 min vs ~45 min, skips snapshot restore)
   make deploy-fleetwise # FleetWise integration (FWE rules + VPC endpoints)
   make deploy-campaign-status # Per-car campaign status table (before data-processing and fleetwise)
   make deploy-simulation # Simulation service (Docker)
   make deploy-commands  # Remote commands (Lambda + API GW + IoT Rule)
   make deploy-ws-fanout # WebSocket fanout (Docker, Kafka → WS bridge)
   ```

6. Optional: deploy the Connected Services portal and the OTA stack. `deploy-all` doesn't include them,
   and they need more setup:
   - The order is the UI stack, then `cms-<stage>-ota`, then the portal.
   - The portal target needs `COGNITO_USER_POOL_ID`, `COGNITO_DOMAIN` and
     `CONNECTED_SERVICES_UI_CALLBACK_ORIGIN`, exported or set in `deployment/config/<stage>.env`, a file
     you create (this repository doesn't ship one). The rest of the setup is in
     [docs/deployment-reference.md § Connected Services portal](./docs/deployment-reference.md#connected-services-portal-connectedservicesuistack).
   - Deploy the OTA stacks (`cms-<stage>-ota`, and `cms-<stage>-ota-detection-global` in us-east-1) with
     `make deploy-ota DEPLOYMENT_STAGE=staging`. It needs three SSM parameters first; see
     [docs/deployment-reference.md § OTA stacks](./docs/deployment-reference.md#ota-stacks-cms-stage-ota).
   - The portal's last step is:
     ```bash
     make deploy-connected-services DEPLOYMENT_STAGE=staging
     ```

7. Seed demo data with one command:
   ```bash
   make bootstrap-demo AWS_PROFILE=default AWS_REGION=us-west-2 DEPLOYMENT_STAGE=staging
   ```
   This runs preflight checks, seeds all catalogs, generates 2 years of fleet telemetry, and checks the
   result. It takes 60-90 minutes with real Location Service routes, or 5-10 minutes with synthetic
   routes (`USE_LOCATION_SERVICES=false`). See
   [docs/deployment-reference.md § Demo fleet seeding](./docs/deployment-reference.md#demo-fleet-seeding-generic-vs-customer-tenant).

   Critical-event rules are not seeded by `deploy-all`. To turn them on, seed the rule rows, enable the
   ones you want, then run `make critical-campaigns` to put the car campaigns on the cars (again after you
   add cars): [docs/DEPLOYMENT.md § Critical events](./docs/DEPLOYMENT.md#critical-events).

8. Get the web console URL:
   ```bash
   aws cloudformation describe-stacks --stack-name cms-staging-ui --query 'Stacks[0].Outputs[?OutputKey==`CloudFrontURL`].OutputValue' --output text --region us-west-2
   ```

### Option 2: Interactive Deployment with Makefile

After steps 1 to 3 of Option 1, `make deploy` asks for your AWS profile and deployment stage, then
lets you deploy one phase at a time or all of them. We recommend one phase at a time.

```bash
make deploy
```

When it finishes, it prints the status of each stack. Get the URL and password as in Option 1 step 8 and
[Running the Guidance](#running-the-guidance).

### Option 3: Clean-deploy validation (advanced, secondary Region)

To check the whole pipeline on a fresh Region (for example before a release or as a disaster-recovery
rehearsal), use the clean-deploy harness. It costs real money while it runs, so it is not a CI gate.

```bash
cd deployment
make clean-deploy-test REGION=ap-northeast-1
```

It runs preflight, bootstrap, all phases, demo seeding and end-to-end checks, then tears everything
down and audits what's left. With the default stage `staging`, the run is a consumer of the stage's us-east-1
stacks (owner `us-west-2` in `config/clean-deploy.env`; set `CMS_STAGE_OWNER_REGION` to the Region where you deployed
`staging`): it doesn't create or delete them, and its Fleet Intelligence caches go under a folder named for its
Region. If this account has no `staging` deployment, set `CMS_STAGE_OWNER_REGION` to the harness Region so the run
owns, creates and later leaves those stacks. See
[`docs/deployment-reference.md` § Stage owner Region](docs/deployment-reference.md#stage-owner-region). Logs go to `~/.cms/clean-deploy/<run-id>/`. The default Region is
`ap-northeast-1`. A full run takes about 45-60 minutes. See
[`docs/deployment-reference.md` § Clean-deploy integration test](docs/deployment-reference.md#clean-deploy-integration-test).

### Security defaults

The template ships with secure defaults for Cognito and API Gateway:

- **Cognito self-signup**: off. Users are created by an administrator (the AdminCreateUser API). Demo
  deployments that need open self-signup opt in with `cdk synth --context cms.allow_self_signup=true`.
- **Identity Pool guest credentials**: off in the stack, so anonymous callers get no AWS IAM credentials.
  `make phase1` (run by `deploy-all`, and by `make deploy` when you pick phase 1 or all phases) turns them on for the `staging` and `prod` stage
  names with `-c cms.allow_unauth_map_auth=true` so the map renders before sign-in; the guest role can
  only use Amazon Location Service. Use a `dev` stage to keep them off.
- **API Gateway authorization**: every `/api/*` route in every stack needs a valid Cognito user pool
  JWT. CORS preflight (OPTIONS) stays open, as browsers require. Two separate APIs use IAM authorization
  instead: the Fleet Intelligence internal API (`/api/v1/fleet-intelligence/internal/*`, open only to the
  paired Agentic Vehicle Experience roles) and one route of the OEM connector admin API (`/admin/oem1/*`,
  deployed only with `CONNECTOR_NAME`). The admin API's other routes take a Cognito JWT and also require
  the `platform-admin` group.
- **WebSocket API authorization**: `$connect` needs a Cognito JWT passed as `?token=<jwt>`; anonymous
  connections get HTTP 401. Demo deployments may opt in to anonymous WebSocket with
  `cdk synth --context cms.allow_unauth_websocket=true`.
- **Vehicle certificates**: each vehicle's certificate only reaches that vehicle's own client IDs and topics.

See `docs/deployment-reference.md` § 'Security context flags' for opting in and checking enforcement. To add users
who sign in through your own SAML or OIDC identity provider to a group automatically, see § 'Account provisioning'
in the same file.

## Deployment Validation

1. **CloudFormation stacks**: in the CloudFormation console, check that every stack whose name starts
   with `cms-{deployment-stage}` shows `CREATE_COMPLETE` (or `UPDATE_COMPLETE`).

2. **DynamoDB tables**: check that these tables exist:
   - `cms-{deployment-stage}-storage-vehicles`
   - `cms-{deployment-stage}-storage-drivers`
   - `cms-{deployment-stage}-storage-trips`
   - `cms-{deployment-stage}-storage-safety-events`
   - `cms-{deployment-stage}-storage-maintenance-alerts`

3. **ElastiCache for Redis**: check that the vehicle state cache is `available`:
   ```bash
   aws elasticache describe-replication-groups --region us-west-2 \
     --query "ReplicationGroups[?Description=='Vehicle state cache - multi-AZ with automatic failover'].[ReplicationGroupId,Status]" --output text
   ```

4. **Amazon Location Service**: check that the map and place index exist:
   ```bash
   aws location list-maps
   aws location list-place-indexes
   ```

5. **MSK cluster**: check the cluster state:
   ```bash
   aws kafka describe-cluster --cluster-arn $(aws kafka list-clusters --query 'ClusterInfoList[0].ClusterArn' --output text)
   ```

6. **API Gateway**: an unsigned request should be refused with HTTP 401, which shows the API is up and
   requires sign-in:
   ```bash
   curl -s -o /dev/null -w '%{http_code}\n' "$(aws cloudformation describe-stacks --stack-name cms-staging-ui --query 'Stacks[0].Outputs[?OutputKey==`APIEndpoint`].OutputValue' --output text --region us-west-2)api/v1/vehicles"
   ```

## Running the Guidance

### Signing in to the web console

1. **Get the URL** from the deployment output, or run:
   ```bash
   aws cloudformation describe-stacks --stack-name cms-staging-ui --query 'Stacks[0].Outputs[?OutputKey==`CloudFrontURL`].OutputValue' --output text
   ```

2. **Open the URL** in a browser.

3. **Default sign-in**:
   - Username: `FleetManager@example.com`
   - Password: generated at deploy time and stored in AWS Secrets Manager (`cms-<stage>-demo-user-password`):
     ```bash
     aws secretsmanager get-secret-value --secret-id cms-staging-demo-user-password \
       --query SecretString --output text --region us-west-2
     ```
   - To rotate it, see `docs/deployment-reference.md` § Demo credential rotation.

### Signing in to the Connected Services portal

The portal has its own CloudFront distribution:

- URL: the `DistributionDomainName` output of the `cms-<stage>-connected-services-ui` stack. The
  `CallbackOrigin` output shows the origin it signs in from, including a custom domain if you set one.
  ```bash
  aws cloudformation describe-stacks --stack-name cms-staging-connected-services-ui \
    --query 'Stacks[0].Outputs[?OutputKey==`DistributionDomainName`].OutputValue' --output text --region us-west-2
  ```
- It uses the same Cognito user pool as the console but only admits users in the `connected-services`
  group; anyone else sees an Unauthorized page. To grant access:
  `aws cognito-idp admin-add-user-to-group --user-pool-id <pool-id> --username <email> --group-name connected-services`.
- Subscribers are separate accounts. An operator creates them in the portal's subscriber administration
  (`POST /admin/subscribers`), which puts them in the `subscriber` group. `scripts/provision-cms-subscriber.py`
  does this for CMS's own telemetry subscription.

### Running the fleet simulator

The cloud simulator runs on Amazon ECS and is driven from the console. No local setup is needed.

1. **Deploy the simulation stack** (included in `make deploy-all`):
   ```bash
   make -C deployment deploy-simulation DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
   ```

2. **Start a simulation** from the **Fleet Simulation** panel (several vehicles) or the **Trip Simulator**
   on a vehicle's page (one vehicle). Each simulated car runs its own FleetWise Edge agent on its own
   virtual CAN bus, and each trip writes CAN traffic to it.

3. **Watch it run**: the simulation panel shows `[SIM]` and `[FWE]` logs together; a vehicle's page has
   separate simulator and FWE log tabs.

A vehicle needs a running FleetWise campaign before a trip can start. Pick one in the Create Vehicle
wizard ("FleetWise campaign"); for an existing vehicle, use `deployment/scripts/deploy_vehicle_campaign.py`.
Cars fed by a carmaker cloud feed don't use campaigns.

By default `make deploy-simulation` pulls pre-built images from public ECR, so you need no local container
builder. To use your own images:

```bash
# Override the default public-registry image with your custom image
PUBLIC_ECR_REGISTRY=<your-registry> PUBLIC_ECR_TAG=<your-tag> \
  make -C deployment deploy-simulation DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

To build the images locally while you change `services/simulation/Dockerfile` or `Dockerfile.fwe`:

```bash
# Requires a local container builder (docker, finch, or podman)
SIM_IMAGE_MODE=asset CDK_DOCKER=finch make -C deployment deploy-simulation \
  DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

For running the simulator on your own machine, see [`services/simulation/README.md`](./services/simulation/README.md#local-simulator-docker--python).

### Expected output

- **Fleet dashboard**: active vehicles, trips and safety events, updated live
- **Vehicles**: the list of vehicles with status and location, and a page per vehicle
- **Drivers**: driver profiles with trip history and safety scores
- **Trips**: each vehicle's Trips & Safety tab lists its trips, and each trip has its own page
- **Safety events**: safety alerts as they happen

## Next Steps

### Customization Options

1. **Collect new signals**: add them to the signal catalog and a vehicle model's decoder manifest, then
   to a campaign. No agent change is needed. See [`docs/migrating-from-fleetwise.md`](./docs/migrating-from-fleetwise.md).
   To add a vehicle model or grow a model's signals, see [`docs/vehicle-models.md`](./docs/vehicle-models.md).
2. **Add custom processing or safety rules**: change the Flink processors in `modules/flink/`.
3. **Connect other systems**: extend the Lambda functions to call third-party fleet or mapping services.
4. **Deploy to more Regions**: see [Supported Regions](#supported-regions).
5. **Add analytics**: pair this Guidance with the Automotive Data Platform guidance, or use Amazon SageMaker
   for predictive maintenance and driver behavior.

### Production Considerations

- **Security**: review the IAM roles and policies for your environment
- **Monitoring**: set up CloudWatch alarms and dashboards, and subscribe someone to the alarm topics
- **Backup**: configure automated backups for DynamoDB tables
- **Scaling**: size the MSK cluster and Flink parallelism for your fleet

## Cleanup

**Warning**: this permanently deletes all resources and data created by this Guidance.

Before you start, check which account your credentials point at (`aws sts get-caller-identity`).

Three stacks in us-east-1 (`cms-<stage>-ui-waf`, `cms-<stage>-ui-analytics` and
`cms-<stage>-ota-detection-global`) belong to the stage's owner Region (`CMS_STAGE_OWNER_REGION`, default the
Region you deploy from) and have termination protection. If the same stage also runs in another Region, that
Region is a consumer: its `cdk destroy --all` doesn't include those stacks. Tear down consumer Regions first and
the owner Region last. See [`docs/deployment-reference.md` § Stage owner Region](./docs/deployment-reference.md#stage-owner-region).

1. **Delete the optional stacks first.** Some stacks only exist in the CDK app when a `DEPLOY_*`
   environment variable switches them on, so `cdk destroy --all` can't see them, and they import values
   from the core stacks. The README's path deploys three of them; delete them with CloudFormation (use your
   own stage and Region):
   ```bash
   for s in connected-services-ui simulation telemetry-integration; do
     aws cloudformation delete-stack --stack-name "cms-staging-$s" --region us-west-2
     aws cloudformation wait stack-delete-complete --stack-name "cms-staging-$s" --region us-west-2
   done
   ```
   Do the same for any other optional stack you turned on (for example the FWE sample lake, or
   `ConnectorStack`, which `CONNECTOR_NAME` switches on). To see what is left:
   `aws cloudformation list-stacks --region us-west-2 --stack-status-filter CREATE_COMPLETE UPDATE_COMPLETE UPDATE_ROLLBACK_COMPLETE ROLLBACK_COMPLETE DELETE_FAILED --query 'StackSummaries[].StackName'`.

2. **Tear down the rest** from `deployment/`, with the venv from `make install` active and the same stage
   and Region:
   ```bash
   cd deployment
   source .venv/bin/activate
   python3 scripts/stage_owner.py release --stage staging --region us-west-2 --yes
   AWS_REGION=us-west-2 DEPLOYMENT_STAGE=staging cdk destroy --all --force
   ```
   The first command turns termination protection off on the three us-east-1 stacks (it refuses outside the
   stage's owner Region). CDK then deletes the stacks in its app in reverse dependency order, including those three
   (WAF, OTA detection and Fleet Intelligence analytics). Run it from the checkout you deployed from: it synthesizes the app, so it needs the Flink JAR
   from the [build prerequisites](#build-prerequisites-read-first). If you used your own domain (Option 1
   step 3), add `-c uiCustomDomain=<your-domain> -c uiCustomDomainCertArn=<acm-certificate-arn>` to the command.
   (`make tear-down-staging` runs the same command but reads a `config/staging.env` file that this
   repository doesn't ship.)

3. **Delete retained resources** after the stacks are gone:
   - **Vehicle identities**: the IoT thing, certificate and `cms/{stage}/vehicle-cert/<vehicleId>` secret of each
     vehicle are created at runtime, so no stack deletes them. Once the stacks are gone,
     `python3 scripts/teardown_region_force.py --region <region> --stage <stage>` (from `deployment/`; `--dry-run`
     first, `--allow-owner-region` in the stage's owner Region) removes them, and also retained user pools,
     stack-made buckets, the stage's Lambda, Flink and ECS log groups, and its tables; the bullets below are then a
     manual fallback. It keeps the OTA audit bucket unless you pass `--delete-ota-audit-trail`
     ([`docs/deployment-reference.md` § Clean-deploy tear-down](./docs/deployment-reference.md#clean-deploy-tear-down)).
   - **S3 buckets**: buckets with explicit names (for example `cms-{stage}-storage-*`, `cms-{stage}-ui-*`)
     are kept on purpose. Empty and delete each one, for example `aws s3 rb s3://<bucket-name> --force`.
     If you deployed OTA (`make deploy-ota`), `cms-{stage}-ota-audit-<region>-<account>` holds the record of who
     released what to which cars: export it (`aws s3 sync s3://<bucket-name> <local-dir>`) before you delete it.
   - **CloudWatch log groups**: CDK does not delete them by default. Remove with:
     `aws logs describe-log-groups --region us-west-2 --log-group-name-prefix "/aws/lambda/cms-{stage}-" --query 'logGroups[].logGroupName' --output text | xargs -I {} aws logs delete-log-group --region us-west-2 --log-group-name {}`
   - **ECS clusters**: the simulation, ws-fanout, commands and OEM1 connector clusters may need deleting
     by hand if their tasks don't stop on their own.
   - If you deployed the paired Agentic Vehicle Experience guidance, tear it down with its own runbook.

## FAQ, known issues, additional considerations, and limitations

### Known Issues

1. **A store-and-forward campaign counts as live coverage.** A vehicle whose only running campaign is
   store-and-forward starts trips with no live telemetry. Workaround: give every vehicle at least one
   running time-based campaign that isn't store-and-forward.
2. **Store-and-forward campaigns can't be assigned from the fleet page.** The fleet page lists them but
   the API refuses them there, and the page shows no error. Assign them through `/api/v1/campaigns/assign`.
   Also note that setting one fleet campaign's status sets it for all of the fleet's campaigns.
3. **MSK cluster creation takes 15-20 minutes.** This is normal.
4. **Flink applications take 5-10 minutes** to start processing data after deployment.

Full text, including the fixed FWE host memory leak, is in [`docs/features.md` § Known Issues](./docs/features.md#known-issues).

### Additional Considerations

- **Data retention**: telemetry rows expire 90 days after they are written (`TELEMETRY_TTL_DAYS`,
  [docs/deployment-reference.md § Telemetry row retention](./docs/deployment-reference.md#telemetry-row-retention-ttl)).
  Consider TTL on other high-volume tables for production. <!-- verify: grep -n "DEFAULT_TTL_DAYS = " modules/flink/src/main/java/com/cms/telemetry/sink/DynamoDBTelemetrySink.java -->
- **Access**: the web apps and APIs are reachable from the internet and protected by Cognito sign-in.
  Add network controls (for example AWS WAF rules or a private edge) to suit your production needs.
- **Scaling**: the default configuration is sized for about 1,000 vehicles. For larger fleets, adjust
  the MSK cluster size and Flink parallelism.

### Limitations

- **Latency**: data is processed with 1-2 seconds of latency.
- **Maps**: map services are tuned for North America and Europe.
- **Vehicle types**: tuned for passenger vehicles. Commercial vehicles need extra configuration.

For feedback, questions or suggestions, use the [issues tab](https://github.com/aws-solutions-library-samples/guidance-for-connected-mobility-on-aws/issues) of this repository.

## Notices

*Customers are responsible for making their own independent assessment of the information in this Guidance. This Guidance: (a) is for informational purposes only, (b) represents AWS current product offerings and practices, which are subject to change without notice, and (c) does not create any commitments or assurances from AWS and its affiliates, suppliers or licensors. AWS products or services are provided "as is" without warranties, representations, or conditions of any kind, whether express or implied. AWS responsibilities and liabilities to its customers are controlled by AWS agreements, and this Guidance is not part of, nor does it modify, any agreement between AWS and its customers.*

## Authors

- AWS Solutions Architecture Team
- AWS Connected Mobility Specialists
