"""
Data Processing Stack
Provides Signal Catalog, Transform Manifests, and Data Source Configuration
"""

from stacks._stage_config import read_stage_bool, read_stage_setting

from aws_cdk import (
    Stack,
    Fn,
    aws_dynamodb as dynamodb,
    aws_s3 as s3,
    aws_s3_deployment as s3deploy,
    aws_lambda as lambda_,
    aws_apigateway as apigw,
    aws_cognito as cognito,
    aws_iam as iam,
    RemovalPolicy,
    Duration,
    CfnOutput
)
from constructs import Construct
import json
import os
import shutil

# ---------------------------------------------------------------------------
# Asset bundling paths — _shared overlay for state_templates_api
# ---------------------------------------------------------------------------

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEPLOYMENT_DIR = os.path.dirname(_HERE)             # deployment/
_REPO_ROOT = os.path.dirname(_DEPLOYMENT_DIR)        # repo root
_DATA_PROC_LAMBDA_SRC = os.path.join(_REPO_ROOT, "services", "data_processing", "lambda")
_SHARED_SRC_DIR = os.path.join(_REPO_ROOT, "services", "_shared")
_DATA_PROC_BUILD_DIR = os.path.join(
    _DEPLOYMENT_DIR, "stacks", ".build", "data_processing_lambda"
)
# The one source copy of the VSS 6.1 renames file (spec 2026-12-07-vss-6-1-signal-alignment D5/D8).
_VSS_RENAMES_SRC = os.path.join(_DEPLOYMENT_DIR, "config", "vss", "renames-6.1.json")


def _bundle_data_processing_lambda() -> str:
    """Stage the data-processing Lambda asset with _shared overlay.

    Copies ``services/data_processing/lambda/`` to the build dir, then overlays
    ``services/_shared/`` as ``_shared/`` so that state_templates_api.py can
    ``from _shared.lks_items import …`` and ``from _shared.state_template_ids import …``.

    The data-processing Lambda has no pip dependencies beyond the AWS Lambda
    runtime (boto3/botocore are built-in), so no pip install step is needed.

    Returns the absolute path to the staged asset directory.
    """
    if not os.path.isdir(_DATA_PROC_LAMBDA_SRC):
        raise FileNotFoundError(
            f"data_processing lambda source dir not found: {_DATA_PROC_LAMBDA_SRC}"
        )
    if not os.path.isdir(_SHARED_SRC_DIR):
        raise FileNotFoundError(
            f"_shared source dir not found: {_SHARED_SRC_DIR}"
        )

    dst = _DATA_PROC_BUILD_DIR
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    os.makedirs(dst, exist_ok=True)

    # Copy the entire lambda/ directory tree (preserve sub-packages like
    # dms_alert_publisher/, dms_ro_cache_invalidator/, etc.).
    shutil.copytree(
        _DATA_PROC_LAMBDA_SRC,
        dst,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
    )

    # Overlay _shared/ — the state-templates modules import from here.
    # Excludes tests/ and compiled artefacts; source-of-truth.
    shutil.copytree(
        _SHARED_SRC_DIR,
        os.path.join(dst, "_shared"),
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "tests", "*.pyc", ".pytest_cache"),
    )

    # VSS 6.1 D8: _shared.vss_aliases reads _shared/vss/renames-6.1.json in a bundle, for the
    # decoder-manifest POST's old-path aliases. Copied at build time; no committed copy under services/.
    if not os.path.isfile(_VSS_RENAMES_SRC):
        raise FileNotFoundError(
            f"VSS renames file not found: {_VSS_RENAMES_SRC}. "
            "deployment/config/vss/renames-6.1.json is the one source copy; do NOT copy it into services/."
        )
    vss_dir = os.path.join(dst, "_shared", "vss")
    os.makedirs(vss_dir, exist_ok=True)
    shutil.copy2(_VSS_RENAMES_SRC, os.path.join(vss_dir, "renames-6.1.json"))

    return os.path.abspath(dst)

# ---------------------------------------------------------------------------
# FWE sample-lake flag — read from deployment/config/<stage>.env at synth.
# Same pattern as lks_sync_enabled_property in fwe_telemetry_stack.py.
# "true" only when the stage file stores FWE_LAKE_ENABLED=true AND region
# equals that file's AWS_REGION. The clean-deploy harness deploys `staging`
# in another region without the lake stack; that gets "false". A typo in
# the value raises ValueError, failing the synth.
# ---------------------------------------------------------------------------
FWE_LAKE_ENABLED_KEY = "FWE_LAKE_ENABLED"


def fwe_lake_enabled_value(stage: str, region: str) -> str:
    """Value of the Lambda env ``FWE_LAKE_ENABLED`` for ``stage`` in ``region``.

    "true" only when ``deployment/config/<stage>.env`` stores
    ``FWE_LAKE_ENABLED=true`` and ``region`` is that file's ``AWS_REGION``.
    The same stage name deployed in another region gets "false": the
    clean-deploy harness deploys ``staging`` in ap-northeast-1 without the
    FWE lake writer. "false" when the file, the key, or ``AWS_REGION`` is
    absent. Any stored value other than true/false raises ``ValueError``
    (via ``read_stage_bool``), so a typo fails the synth rather than
    silently reverting to "false".
    """
    if read_stage_bool(stage, FWE_LAKE_ENABLED_KEY) is not True:
        return "false"
    home_region = read_stage_setting(stage, "AWS_REGION")
    return "true" if home_region and home_region == region else "false"


class DataProcessingStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, cs_portal_client_override: str | None = None,
                 **kwargs):
        """``cs_portal_client_override``: app.py's ``CS_PORTAL_COGNITO_CLIENT_ID`` (``stacks/cs_portal_sign_in.py``);
        when set, the API's ``CS_PORTAL_CLIENT_ID`` is this id instead of the UIStack export."""
        super().__init__(scope, construct_id, **kwargs)

        # Derive stage and region from the construct id (e.g. "cms-staging-data-processing").
        deployment_stage = os.environ.get('DEPLOYMENT_STAGE', 'dev')
        stack_region = getattr(self, 'region', os.environ.get('AWS_DEFAULT_REGION', 'us-east-1'))

        # Optional Cognito lock-down for the data-processing API.
        #
        # The CMS User Pool is always imported from the ui_stack via a
        # cross-stack reference. `CMS_EXTRA_USER_POOL_IDS` (comma-separated)
        # lets iOS-only or partner pools also access the API.
        cms_extra_pool_ids = [
            p.strip() for p in os.environ.get('CMS_EXTRA_USER_POOL_IDS', '').split(',')
            if p.strip()
        ]
        
        # ===================================================================
        # 1. Signal Catalog Table
        # ===================================================================
        self.signal_catalog_table = dynamodb.Table(
            self, 'SignalCatalog',
            table_name=f'cms-{deployment_stage}-signal-catalog',
            partition_key=dynamodb.Attribute(
                name='signal_group',
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name='signal_name',
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
        )
        
        # Add GSIs
        self.signal_catalog_table.add_global_secondary_index(
            index_name='signal-name-index',
            partition_key=dynamodb.Attribute(
                name='signal_name',
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL
        )
        
        self.signal_catalog_table.add_global_secondary_index(
            index_name='status-index',
            partition_key=dynamodb.Attribute(
                name='status',
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name='signal_name',
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL
        )
        
        # ===================================================================
        # 1b. Event Catalog Table
        # ===================================================================
        self.event_catalog_table = dynamodb.Table(
            self, 'EventCatalog',
            table_name=f'cms-{deployment_stage}-event-catalog',
            partition_key=dynamodb.Attribute(
                name='event_id',
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
        )
        
        # ===================================================================
        # 1c. Decoder Manifest Table
        # ===================================================================
        self.decoder_manifest_table = dynamodb.Table(
            self, 'DecoderManifest',
            table_name=f'cms-{deployment_stage}-decoder-manifest',
            partition_key=dynamodb.Attribute(
                name='pk',
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name='sk',
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
        )

        # ===================================================================
        # 1c2. Model Manifest Table (FleetWise Vehicle Model)
        #
        # A vehicle model defines which signals a given vehicle platform emits.
        # Mirrors the decoder-manifest schema (pk=MODEL#{name}#{version},
        # sk=MODEL#{name}). Created out-of-band 2026-05-20 for the Acme Motors
        # demo and reconciled into CDK here. RETAIN policy preserves seeded
        # data through stack updates — the cms-prod-data-processing stack does
        # not own the demo seed lifecycle.
        # ===================================================================
        self.model_manifest_table = dynamodb.Table(
            self, 'ModelManifest',
            table_name=f'cms-{deployment_stage}-model-manifest',
            partition_key=dynamodb.Attribute(
                name='pk',
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name='sk',
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
        )
        
        # ===================================================================
        # 1d. Campaigns Table
        # ===================================================================
        self.campaigns_table = dynamodb.Table(
            self, 'Campaigns',
            table_name=f'cms-{deployment_stage}-campaigns',
            partition_key=dynamodb.Attribute(
                name='campaignId',
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
        )
        self.campaigns_table.add_global_secondary_index(
            index_name='status-index',
            partition_key=dynamodb.Attribute(
                name='status',
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL
        )
        self.campaigns_table.add_global_secondary_index(
            index_name='targetArn-index',
            partition_key=dynamodb.Attribute(
                name='targetArn',
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL
        )
        self.campaigns_table.add_global_secondary_index(
            index_name='sourceFleetId-index',
            partition_key=dynamodb.Attribute(
                name='sourceFleetId',
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL
        )
        
        # ===================================================================
        # 2. Data Source Configurations Table
        # ===================================================================
        self.data_source_configs_table = dynamodb.Table(
            self, 'DataSourceConfigs',
            table_name=f'cms-{deployment_stage}-data-source-configs',
            partition_key=dynamodb.Attribute(
                name='source_id',
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
        )
        
        # Add GSI
        self.data_source_configs_table.add_global_secondary_index(
            index_name='source-type-index',
            partition_key=dynamodb.Attribute(
                name='source_type',
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL
        )
        
        # ===================================================================
        # 3. Transform Manifests S3 Bucket
        # ===================================================================
        self.manifests_bucket = s3.Bucket(
            self, 'TransformManifests',
            bucket_name=f'cms-{deployment_stage}-transform-manifests-{self.region}-{self.account}',
            versioned=True,
            encryption=s3.BucketEncryption.S3_MANAGED,
            removal_policy=RemovalPolicy.RETAIN,
            lifecycle_rules=[
                s3.LifecycleRule(
                    noncurrent_version_expiration=Duration.days(90)
                )
            ]
        )
        
        # ===================================================================
        # 4. Upload Default Manifests to S3
        # ===================================================================
        s3deploy.BucketDeployment(
            self, 'DefaultManifests',
            sources=[
                s3deploy.Source.asset('../services/data_processing/manifests')
            ],
            destination_bucket=self.manifests_bucket,
            destination_key_prefix='manifests/'
        )
        
        # ===================================================================
        # 5. Data Processing API Lambda
        # ===================================================================
        # Load LKS settings from lks.json so the Lambda has the correct values.
        _lks_config_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "config", "lks.json",
        )
        with open(_lks_config_path) as _f:
            _lks_config = json.load(_f)
        _lks_settings = _lks_config["settings"]

        # Stage the Lambda asset with _shared overlaid.
        _data_proc_asset_path = _bundle_data_processing_lambda()

        self.api_lambda = lambda_.Function(
            self, 'DataProcessingAPI',
            function_name=f'cms-{deployment_stage}-data-processing-api',
            runtime=lambda_.Runtime.PYTHON_3_11,
            handler='data_processing_api.handler',
            code=lambda_.Code.from_asset(_data_proc_asset_path),
            environment={
                'SIGNAL_CATALOG_TABLE': self.signal_catalog_table.table_name,
                'DATA_SOURCE_CONFIGS_TABLE': self.data_source_configs_table.table_name,
                'MANIFESTS_BUCKET': self.manifests_bucket.bucket_name,
                'DECODER_MANIFEST_TABLE': self.decoder_manifest_table.table_name,
                'MODEL_MANIFEST_TABLE': self.model_manifest_table.table_name,
                'CAMPAIGNS_TABLE': self.campaigns_table.table_name,
                'FLEETS_TABLE_NAME': f'cms-{deployment_stage}-storage-fleets',
                # VIN-to-fleet lookup used by assign_campaign's ownership check
                # (FGS1.1).  The env var was absent before this change; the
                # Lambda defaulted to 'cms-prod-vehicles' which is the wrong name
                # pattern AND had no IAM grant — the fleetId path was dead in
                # production.  See decisions.md § "FGS1.1: CDK changes".
                'VEHICLES_TABLE': f'cms-{deployment_stage}-storage-vehicles',
                # T3.4: campaign-status table — Query by vehicleId or campaignId.
                'VEHICLE_CAMPAIGN_STATUS_TABLE': f'cms-{deployment_stage}-vehicle-campaign-status',
                # Whether the FWE sample lake is deployed with its writer.
                # Read from deployment/config/<stage>.env at synth (same
                # pattern as LKS_SYNC_ENABLED in fwe_telemetry_stack.py).
                # 'true' only when the stage file sets FWE_LAKE_ENABLED=true
                # AND region equals that file's AWS_REGION. The writer is what
                # actually stores multi-sample uploads (spec D9).
                'FWE_LAKE_ENABLED': fwe_lake_enabled_value(deployment_stage, stack_region),
                # LKS state-template tables (T3.3a: wires /state-templates routes).
                'STATE_TEMPLATES_TABLE': f'cms-{deployment_stage}-state-templates',
                'LKS_VEHICLE_STATE_TABLE': f'cms-{deployment_stage}-lks-vehicle-state',
                # LKS settings (from lks.json) used by template validation and
                # assignment limits.  Passed as a JSON blob so the Lambda can
                # construct the settings dict without reading a file.
                'LKS_SETTINGS_JSON': json.dumps(_lks_settings),
                # Prompt 302: connected-services grants need an ID token for the CS portal's app client
                # (issues/2026-12-15-cs-portal-backends-aud-pin). UIStack export; never read from the token.
                'CS_PORTAL_CLIENT_ID': (cs_portal_client_override
                                        or Fn.import_value(f'cms-{deployment_stage}-ui-cs-portal-client-id')),
            },
            timeout=Duration.seconds(30),
            memory_size=512
        )
        
        # Grant permissions
        self.signal_catalog_table.grant_read_write_data(self.api_lambda)
        self.data_source_configs_table.grant_read_write_data(self.api_lambda)
        self.decoder_manifest_table.grant_read_write_data(self.api_lambda)
        self.model_manifest_table.grant_read_write_data(self.api_lambda)
        self.campaigns_table.grant_read_write_data(self.api_lambda)
        self.manifests_bucket.grant_read_write(self.api_lambda)
        # Read-only access to fleets table for live vehicleCount computation
        self.api_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:GetItem'],
            resources=[f'arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{deployment_stage}-storage-fleets'],
        ))
        # VIN-to-fleet lookup for assign_campaign's ownership check (FGS1.1).
        # Two operations, both scoped to the narrowest possible resource ARNs:
        #   - dynamodb:Query  on the vin-index GSI ARN only (not the whole table)
        #   - dynamodb:GetItem on the table ARN only (not a wildcard)
        # A wildcard resource (table/*) would grant access to every index and the
        # table itself; the grant-scope mutation test verifies that widening to a
        # wildcard causes a test failure.  See decisions.md § "FGS1.1: CDK changes".
        self.api_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:Query'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{deployment_stage}-storage-vehicles/index/vin-index'
            ],
        ))
        self.api_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:GetItem'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{deployment_stage}-storage-vehicles'
            ],
        ))
        # T3.4: campaign-status table — Query by vehicleId (table) and campaignId (index).
        # Scoped to exact ARNs; no wildcard.
        self.api_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:Query'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{deployment_stage}-vehicle-campaign-status',
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{deployment_stage}-vehicle-campaign-status/index/campaignId-index',
            ],
        ))
        # LKS state-templates table: full read/write for template CRUD (T3.3a).
        # Scoped to the table ARN and its vin-index GSI; no wildcard resource.
        # Query on the table itself: list_assignments reads a template's ASSIGN# rows by pk.
        self.api_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="LksStateTemplatesReadWrite",
            actions=[
                "dynamodb:GetItem",
                "dynamodb:PutItem",
                "dynamodb:UpdateItem",
                "dynamodb:DeleteItem",
                "dynamodb:Query",
                "dynamodb:Scan",
            ],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}"
                f":table/cms-{deployment_stage}-state-templates"
            ],
        ))
        self.api_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="LksStateTemplatesVinIndexQuery",
            actions=["dynamodb:Query"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}"
                f":table/cms-{deployment_stage}-state-templates/index/vin-index"
            ],
        ))
        # LKS vehicle-state table: read-only (the ingest Lambda handles writes).
        # The data-processing API reads SESSION# items via GetItem (_cars_watching).
        # No Query is needed here; the vin-index Query is on state-templates only.
        self.api_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="LksVehicleStateRead",
            actions=["dynamodb:GetItem"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}"
                f":table/cms-{deployment_stage}-lks-vehicle-state"
            ],
        ))
        
        # ===================================================================
        # 6. API Gateway REST API
        # ===================================================================
        # Import the CMS User Pool from the ui_stack via cross-stack reference.
        # Partner pools in CMS_EXTRA_USER_POOL_IDS are added alongside.
        ui_construct_id = f'cms-{deployment_stage}-ui'
        cms_user_pool = cognito.UserPool.from_user_pool_arn(
            self, 'ImportedCMSUserPool',
            user_pool_arn=Fn.import_value(f'{ui_construct_id}-user-pool-arn'),
        )
        authorized_pools = [cms_user_pool] + [
            cognito.UserPool.from_user_pool_id(self, f'ExtraUserPool{i}', pid)
            for i, pid in enumerate(cms_extra_pool_ids)
        ]
        api_authorizer = apigw.CognitoUserPoolsAuthorizer(
            self, 'DataProcessingAuthz',
            authorizer_name=f'cms-{deployment_stage}-data-processing-authz',
            cognito_user_pools=authorized_pools,
        )
        default_method_options = apigw.MethodOptions(
            authorization_type=apigw.AuthorizationType.COGNITO,
            authorizer=api_authorizer,
        )

        self.api = apigw.LambdaRestApi(
            self, 'DataProcessingRestAPI',
            rest_api_name=f'cms-{deployment_stage}-data-processing-api',
            handler=self.api_lambda,
            proxy=True,
            default_cors_preflight_options=apigw.CorsOptions(
                allow_origins=apigw.Cors.ALL_ORIGINS,
                allow_methods=apigw.Cors.ALL_METHODS,
                allow_headers=['Content-Type', 'Authorization']
            ),
            default_method_options=default_method_options,
        )

        CfnOutput(
            self, 'AuthorizationMode',
            value='COGNITO_USER_POOLS',
            description='Whether the API is locked down to Cognito users'
        )
        
        # ===================================================================
        # Outputs
        # ===================================================================
        CfnOutput(
            self, 'SignalCatalogTableName',
            value=self.signal_catalog_table.table_name,
            description='Signal Catalog DynamoDB Table'
        )
        
        CfnOutput(
            self, 'DataSourceConfigsTableName',
            value=self.data_source_configs_table.table_name,
            description='Data Source Configurations Table'
        )
        
        CfnOutput(
            self, 'ManifestsBucketName',
            value=self.manifests_bucket.bucket_name,
            description='Transform Manifests S3 Bucket'
        )
        
        CfnOutput(
            self, 'APIEndpoint',
            value=self.api.url,
            description='Data Processing API Endpoint'
        )
        
        # Export for other stacks
        self.signal_catalog_table_name = self.signal_catalog_table.table_name
        self.data_source_configs_table_name = self.data_source_configs_table.table_name
        self.manifests_bucket_name = self.manifests_bucket.bucket_name
        self.api_endpoint = self.api.url
