"""
UI Stack - Frontend, API Gateway, and Cognito authentication
"""

import copy
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from aws_cdk import (
    Stack,
    NestedStack,
    SymlinkFollowMode,
    aws_cognito as cognito,
    aws_s3 as s3,
    aws_s3_deployment as s3deploy,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_apigateway as apigateway,
    aws_apigatewayv2 as apigatewayv2,
    aws_lambda as lambda_,
    aws_iam as iam,
    aws_dynamodb as dynamodb,
    aws_ec2 as ec2,
    aws_location as location,
    aws_certificatemanager as acm,
    aws_route53 as route53,
    aws_route53_targets as route53_targets,
    aws_logs as logs,
    aws_secretsmanager as secretsmanager,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_sns as sns,
    aws_kms as kms,
    aws_events as events,
    aws_events_targets as events_targets,
    custom_resources as custom_resource,
    CustomResource,
    CfnOutput,
    CfnDeletionPolicy,
    Duration,
    Fn,
    RemovalPolicy,
    Size
)
from constructs import Construct
from typing import Dict

# Fail-closed synth guard for the account-provisioning feature gate.
# Same import shape app.py uses for aspects/{bucket_retain_aspect,domain_alias_guard}.
from aspects.provisioning_guards import (
    _check_brand_audit_summary,
    _grep_fail_open_patched,
    _require_client_idp_config,
    _require_external_signup_config,
    _require_internal_provisioning_config,
    _require_provisioning_guards,
    _require_signup_flag_coupled,
)
from stacks.federate_oidc import client_secret_reference, federate_oidc_settings
from stacks.cs_portal_sign_in import DEFAULT_IDENTITY_PROVIDER as CS_PORTAL_DEFAULT_IDP
from stacks import cms_ui_sign_in
from stacks.cognito_pool_waf import CognitoPoolWaf
from stacks import _fleet_intelligence_naming as fi_naming
from stacks import _stage_owner
from stacks._trips_indexes import TRIPS_TOTALS_INDEX
from stacks._platform_keys import load_contract, write_platform_keys
import json
import boto3
import botocore


# Files in the frontend build/ that must never reach the public bucket.
# Vite copies public/ into build/ verbatim, and public/ can hold gitignored
# per-developer configs (runtimeConfig.default.json, runtimeConfig.<user>-CMS.json)
# naming old Cognito pools, identity pools and API ids. The app reads only
# /runtimeConfig.json, which FrontendDeployment writes from Source.json_data.
# Glob patterns in CDK's default IgnoreMode.GLOB (case-sensitive, any depth);
# "runtimeConfig.*.json" does not match "runtimeConfig.json". A file named in another
# case (RuntimeConfig.x.JSON) would get past this and both Makefile finds, so keep the
# canonical name (modules/cms_ui/source/frontend/switch-profile.sh writes it). `make ui-quick-deploy`
# deletes the same files before its sync.
# See issues/2026-11-08-phase1-ships-per-developer-runtime-configs/.
FRONTEND_ASSET_EXCLUDE = ("runtimeConfig.*.json",)

# Command Center (spec 2026-12-11-command-center § D1, § D3, § D4).
_COMMAND_CENTER_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "services", "command_center",
)
COMMAND_CENTER_THRESHOLDS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config", "command_center_thresholds.json",
)


def command_center_thresholds_json(path: str = COMMAND_CENTER_THRESHOLDS_PATH) -> str:
    """The threshold document as compact JSON, validated with the Lambda's own loader.

    Ships the raw document (the Lambda renders texts at init); validating here means an
    invalid document fails synth with the loader's ``ValueError`` rather than every
    Command Center Lambda's cold start.
    """
    import importlib.util  # noqa: PLC0415

    with open(path) as fh:
        doc = json.load(fh)
    added = _COMMAND_CENTER_DIR not in sys.path
    if added:
        sys.path.insert(0, _COMMAND_CENTER_DIR)  # thresholds.py does ``import contract``
    try:
        spec = importlib.util.spec_from_file_location(
            "_cms_command_center_thresholds",
            os.path.join(_COMMAND_CENTER_DIR, "thresholds.py"),
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.load(copy.deepcopy(doc))
    finally:
        if added:
            sys.path.remove(_COMMAND_CENTER_DIR)
    return json.dumps(doc, separators=(",", ":"))


COMMAND_CENTER_BUNDLED_THRESHOLDS = os.path.join(_COMMAND_CENTER_DIR, "command_center_thresholds.json")


def check_command_center_bundled_thresholds(
        source: str = COMMAND_CENTER_THRESHOLDS_PATH,
        bundled: str = COMMAND_CENTER_BUNDLED_THRESHOLDS) -> None:
    """Fail synth unless the Lambda bundle's threshold copy is byte-equal to the config.

    The Command Center Lambdas read the bundled copy (Lambda caps environment variables at
    4 KB; issue 2026-12-12-command-center-thresholds-env-over-4kb).
    """
    with open(source, "rb") as a, open(bundled, "rb") as b:
        if a.read() != b.read():
            raise ValueError(
                f"{bundled} differs from {source}: run `cp {source} {bundled}`")


def check_command_center_readers() -> None:
    """Fail synth when a ``_shared/`` reader copy differs from its source."""
    subprocess.run(
        [sys.executable,
         os.path.join(_COMMAND_CENTER_DIR, "tools", "copy_readers.py"), "--check"],
        check=True,
    )


def _lookup_stack_output(stack_name: str, output_key: str, region: str) -> str:
    """Resolve a sibling stack's output at synth time.
    Returns empty string if the stack or output doesn't exist yet -
    this lets the UI stack be deployed standalone before siblings."""
    try:
        cfn = boto3.client('cloudformation', region_name=region)
        resp = cfn.describe_stacks(StackName=stack_name)
        for output in resp['Stacks'][0].get('Outputs', []):
            if output['OutputKey'] == output_key:
                return output['OutputValue']
    except (botocore.exceptions.ClientError, botocore.exceptions.NoCredentialsError, Exception):
        pass
    return ""


def _lookup_cognito_domain(user_pool_id: str, region: str) -> str:
    """Return the user pool's Hosted UI domain (auth.<region>.amazoncognito.com)
    or empty string if none configured yet."""
    try:
        cidp = boto3.client('cognito-idp', region_name=region)
        resp = cidp.describe_user_pool(UserPoolId=user_pool_id)
        domain = resp.get('UserPool', {}).get('Domain')
        if domain:
            return f"{domain}.auth.{region}.amazoncognito.com"
    except Exception:
        pass
    return ""


def _lookup_secret_version_id(secret_name: str, region: str) -> str:
    """Return the AWSCURRENT version id of *secret_name*, or ``""`` if the secret
    does not exist yet or AWS credentials are unavailable.

    Why this exists.  ``SetDemoUserPassword`` (``Custom::CmsDemoUserPassword``) must
    re-run its handler whenever the demo password is rotated so the new value is
    propagated to Cognito.  CloudFormation sends an ``Update`` event only when at
    least one resource property has changed.  ``SecretVersionId`` carries the
    ``AWSCURRENT`` version id so that a rotation (which increments the version)
    produces a property diff → ``Update`` → handler re-applies the new value.

    The degrade-to-``""`` contract mirrors ``_lookup_stack_output`` and
    ``_lookup_cognito_domain``:

    * First deploy — secret does not exist yet → ``ResourceNotFoundException`` →
      returns ``""``; ``Create`` still runs because the resource is new.
    * Synth without credentials → ``NoCredentialsError`` → returns ``""``; this
      produces a spurious ``Update`` on the next credentialled synth (idempotent
      re-apply, documented in spec § Design as the honest trade-off).
    * Steady state, no rotation → same version id; no property diff; no ``Update``.
    * After rotation → new version id; property diff → ``Update`` → password
      re-applied.

    Regressed:  n/a — this is a new helper, introduced by
    ``.kiro/specs/2026-08-04-cms-demo-credential-out-of-template/``.
    """
    try:
        sm = boto3.client("secretsmanager", region_name=region)
        resp = sm.describe_secret(SecretId=secret_name)
        for version_id, stages in resp.get("VersionIdsToStages", {}).items():
            if "AWSCURRENT" in stages:
                return version_id
    except (botocore.exceptions.ClientError, botocore.exceptions.NoCredentialsError):
        pass
    except Exception:
        pass
    return ""


# Keys that may legitimately appear to be credential-shaped in a custom-resource
# property or CfnOutput but are known to be safe (e.g. they resolve to an ARN
# or a token, not a plaintext credential value).  Per-entry comments are
# mandatory — adding a key is a visible diff so the next reviewer knows it was
# deliberate.
_CREDENTIAL_KEY_ALLOWLIST: frozenset = frozenset({
    # ARN of the Secrets Manager secret — resolves to a token at synth time;
    # never carries the plaintext password.
    "DemoUserPasswordSecretArn",
    # The version id of AWSCURRENT — a UUID-shaped opaque id, not a credential.
    "SecretVersionId",
    # The secret ARN passed as a handler property — this is an ARN, not the value.
    "SecretArn",
    # ARN of the shared persona-passwords secret (JSON keyed by email).
    # Resolves to a token / ARN at synth time; never carries plaintext passwords.
    # Adopted via Secret.from_secret_name_v2 — spec constraint: must NOT recreate
    # the secret over the existing name (would invalidate the 2026-08-05 rotations).
    "DemoPersonaPasswordsSecretArn",
})


def _assert_no_plaintext_credential_in_template(stack: "Stack") -> None:  # noqa: F821
    """Raise ``ValueError`` if the synthesized template contains a plaintext
    credential in any custom-resource property, ``CfnOutput``, or
    ``AWS::SecretsManager::Secret.Properties.SecretString``.

    Why this exists.  ``deployment/stacks/ui_stack.py`` previously wrote the CMS
    demo password into the CloudFormation template in three places, including a
    ``CfnOutput`` named ``DefaultUserPassword`` readable by any principal holding
    ``cloudformation:DescribeStacks``.  The exposure was identified and dropped
    three times (2026-05-26, 2026-06-19, 2026-08-04) without enforcement.

    Failure mode that motivated this.  Each of the three prior reviews classified
    the finding as a *suggestion* or a *deferred action*, and the absence of a
    synth-time gate meant a spec that removed the exposure could not prove the fix
    held — just as ``DRIVER_SELF_GUARD_ENABLED=true`` was committed on 2026-07-16
    but the guard sat inert in prod for 18 days until the same fail-closed pattern
    caught it.  See ``issues/2026-08-04-prod-demo-credential-plaintext-in-cfn-template/``.

    Two independent checks; both are load-bearing:

    1. **Value check.**  If ``CMS_DEMO_DEFAULT_PASSWORD`` is set in the environment,
       its value must not appear in any resolved property or output value.  Fails on
       any synth where the deploying shell still exports the old credential.

    2. **Shape check.**  Any property key or output name matching
       ``/password|passwd|secret|credential/i`` whose resolved value is a plain
       string literal raises.  Unresolved tokens, ``Fn::`` intrinsics, and ARN-shaped
       values pass.  This check is what gives the guard teeth once
       ``CMS_DEMO_DEFAULT_PASSWORD`` stops being exported — which is exactly the state
       this spec creates.  A guard implementing only the value check is **inert** on
       any synth where the env var is unset, i.e. every synth in the new world.

    Covered resource types:

    - ``Custom::*`` and ``AWS::CloudFormation::CustomResource`` — all properties.
    - ``AWS::SecretsManager::Secret`` — the ``SecretString`` property only.  This
      closes the gap where a future contributor reaches for
      ``SecretValue.unsafe_plain_text()`` on a *new* secret.  The correct alternative
      is ``generate_secret_string``, which sets no ``SecretString`` property at all.
      See ``issues/2026-08-04-prod-demo-credential-plaintext-in-cfn-template/`` § Fix
      Group 2.
    - ``CfnOutput`` — the output value.

    Allowlist: ``_CREDENTIAL_KEY_ALLOWLIST`` (module-level frozenset).  Adding an
    entry is a visible diff; the per-entry comment is mandatory.
    """
    import re

    credential_pattern = re.compile(
        r"password|passwd|secret|credential", re.IGNORECASE
    )
    # ARN-shaped values are exempt from the shape check — they are resource
    # identifiers, not secrets.
    arn_pattern = re.compile(r"^arn:[a-z0-9\-]+:")

    env_value = os.environ.get("CMS_DEMO_DEFAULT_PASSWORD", "")

    issue_ref = "issues/2026-08-04-prod-demo-credential-plaintext-in-cfn-template/"

    def _check_value(resolved, key: str, resource_path: str) -> None:
        """Apply both checks to a single resolved value."""
        # ---- Check 1: value check (env-var match) ----
        if env_value and isinstance(resolved, str) and env_value in resolved:
            raise ValueError(
                f"Plaintext credential detected in template: "
                f"resource={resource_path!r}, key={key!r} contains the value of "
                f"CMS_DEMO_DEFAULT_PASSWORD. "
                f"See {issue_ref}"
            )

        # ---- Check 2: shape check (credential-named key with plain string) ----
        if key in _CREDENTIAL_KEY_ALLOWLIST:
            return
        if not credential_pattern.search(key):
            return
        # Key matches /password|passwd|secret|credential/i — inspect the value.
        if not isinstance(resolved, str):
            # A dict / list is a Token / Fn:: intrinsic — safe.
            return
        if arn_pattern.match(resolved):
            # ARN-shaped literal — exempt.
            return
        # Non-ARN plain string in a credential-shaped key — this is the exposure.
        raise ValueError(
            f"Plaintext credential detected in template: "
            f"resource={resource_path!r}, key={key!r} has a plain string value "
            f"in a credential-shaped property/output. "
            f"Use a Secrets Manager reference or a CDK token instead. "
            f"See {issue_ref}"
        )

    # Walk every node in the construct tree.
    from aws_cdk import CfnResource as _CfnResource, CfnOutput as _CfnOutput

    for node in stack.node.find_all():
        # ---- Custom resources ----
        if isinstance(node, _CfnResource):
            cfn_type = getattr(node, "cfn_resource_type", "") or ""

            if (
                cfn_type.startswith("Custom::")
                or cfn_type == "AWS::CloudFormation::CustomResource"
            ):
                # Properties are in node._cfn_properties (L1 construct internal).
                raw_props = getattr(node, "_cfn_properties", {}) or {}
                for prop_key, prop_val in raw_props.items():
                    resolved = stack.resolve(prop_val)
                    resource_path = node.node.path
                    _check_value(resolved, prop_key, resource_path)

            elif cfn_type == "AWS::SecretsManager::Secret":
                # Catch a future contributor reaching for SecretValue.unsafe_plain_text()
                # on a new secret — that path writes the literal into SecretString and
                # this guard would not have fired under the old Custom::* filter.
                # The correct alternative is generate_secret_string, which does NOT
                # set the secretString property at all.  See spec § Decision 1.
                raw_props = getattr(node, "_cfn_properties", {}) or {}
                secret_string_val = raw_props.get("secretString")
                if secret_string_val is not None:
                    resolved = stack.resolve(secret_string_val)
                    resource_path = node.node.path
                    # Use key name "SecretString" so _check_value's credential pattern
                    # fires (contains "secret").
                    _check_value(resolved, "SecretString", resource_path)

        # ---- CfnOutputs ----
        elif isinstance(node, _CfnOutput):
            output_id = node.node.id
            raw_val = getattr(node, "value", None)
            if raw_val is not None:
                resolved = stack.resolve(raw_val)
                _check_value(resolved, output_id, f"Outputs/{output_id}")


def _build_bedrock_agents_dict(stack, import_stack_name: str = "") -> dict:
    """(Retired 2026-09-06) VFO Bedrock Agents stack was removed per spec
    `2026-09-05-cms-vfo-teardown`. The runtimeConfig `bedrockAgent.agents`
    key is retained as an empty dict for one-release back-compat with any
    external consumer that might read it; new consumers should target
    `services/fleet_intelligence/` (Tier 1) or CVX's `/assistant/chat`
    endpoint instead.
    """
    _ = (stack, import_stack_name)  # accepted for signature stability; ignored
    return {}


# Stages that may deploy with the driver-self guard OFF. Deliberately a denylist of
# known development stages rather than an allowlist of deployed ones: an
# unrecognised or misspelled stage must fail closed, because the failure mode of
# guessing wrong is a production API that does not constrain driver-scoped tokens.
_GUARD_OPTIONAL_STAGES = frozenset({"", "dev", "development", "local", "test"})


# ── External-UI callback-URL registry (spec 2026-09-03-cms-auth-api-core-extraction) ──
#
# Every standalone frontend that shares this user pool and this app client MUST
# register its OAuth origin here — one entry per frontend, one line to add.
#
# Background: the DMS dealer console (an external frontend on its own
# CloudFront distribution) was the first frontend to need this treatment.
# It shares the pool and client per that spec's Decision 2, but lives on
# its own CloudFront distribution whose default domain is allocated at
# deploy time and cannot be derived. A CDK context key carrying the
# https:// origin is the established pattern.
#
# How the registry works: when a key in this list is set via CDK context
# (`-c <key>=https://…`), UIStack appends `<origin>/auth/callback` to
# CallbackURLs and `<origin>/` to LogoutURLs on the UserPoolClient. Entries are
# appended in list order, after the primary CMS UI origin.
#
# When ALL entries are unset (the default), the emitted UserPoolClient properties
# are byte-identical to the pre-registry state. This is what keeps
# `test_client_idp_config.py::test_staging_still_gets_a_real_callback` — an
# exact-equality assertion on CallbackURLs — passing untouched.
#
# To onboard a new frontend authenticating against this pool:
#   1. Add its CDK context key name to this list (one line).
#   2. Pass `-c <key>=https://<your-origin>` in your deploy command.
#   Do NOT add a new `if _<frontend>_callback_origin:` block elsewhere in this
#   file — that is the copy-paste pattern this registry was created to eliminate.
#
# Security: every value is validated to be an https:// origin at synth time.
# An http:// or bare-host value raises ValueError before CDK produces a template.
EXTERNAL_UI_CALLBACK_CONTEXT_KEYS: list[str] = [
    "dmsUiCallbackOrigin",   # DMS standalone-UI (spec 2026-08-31-dms-standalone-ui, T3.2)
    "connectedServicesUiCallbackOrigin",  # Connected Services portal (spec 2026-09-04-cms-connected-services-portal-v2, T9.2)
]


def cs_portal_client_id_export(ui_stack_id: str) -> str:
    """Export naming the app client the CS portal signs in with (``cms-<stage>-ui-cs-portal-client-id``).

    Imported by OtaStack (``OTA_USER_CLIENT_ID``), DataProcessingStack, SimulationStack and SubscriptionsStack
    (``CS_PORTAL_CLIENT_ID``), and read by ``make deploy-connected-services``, so the portal and its backends cannot
    drift apart (p255 review c1 S4). ``CS_PORTAL_COGNITO_CLIENT_ID`` replaces every one of those reads at once
    (``stacks/cs_portal_sign_in.py``)."""
    return f"{ui_stack_id}-cs-portal-client-id"


CS_PORTAL_OAUTH_SCOPES = ("openid", "email", "profile")
"""What the portal's ``buildAuthorizeUrl`` requests (modules/connected_services_ui/src/auth.ts)."""


def cs_portal_client(scope, *, user_pool, portal_origin: str, federate_allowed: bool, federate_idp=None,
                     identity_provider: str = CS_PORTAL_DEFAULT_IDP):
    """The Connected Services portal's provider-only app client, or ``None`` when the stage cannot have one.

    ``None`` when *portal_origin* is empty or *federate_allowed* is false (the pool client does not permit
    *identity_provider*): the portal then keeps CMSUserPoolClient. Otherwise: *identity_provider* the only provider
    (setting ``CS_PORTAL_IDENTITY_PROVIDER``, default the provider this stack creates; ``stacks/cs_portal_sign_in.py``), the
    authorization-code grant only (no implicit), refresh-token auth the only explicit flow (no password, SRP, custom or
    USER_AUTH), no secret, callback and logout URLs on the portal origin only. Spec
    ``.kiro/specs/2026-12-14-cs-portal-federate-client/``."""
    origin = (portal_origin or "").strip().rstrip("/")
    if not origin or not federate_allowed:
        return None
    if not origin.startswith("https://"):
        raise ValueError(f"connectedServicesUiCallbackOrigin must be an https:// origin (got {origin!r})")
    client = cognito.UserPoolClient(
        scope, "ConnectedServicesPortalClient",
        user_pool=user_pool,
        generate_secret=False,
        supported_identity_providers=[cognito.UserPoolClientIdentityProvider.custom(identity_provider)],
        o_auth=cognito.OAuthSettings(
            flows=cognito.OAuthFlows(authorization_code_grant=True),
            scopes=[cognito.OAuthScope.custom(s) for s in CS_PORTAL_OAUTH_SCOPES],
            callback_urls=[f"{origin}/auth/callback"],
            logout_urls=[f"{origin}/"],
        ),
        prevent_user_existence_errors=True,
        enable_token_revocation=True,
        # The portal never uses the refresh token (it keeps only the access and ID tokens), but /oauth2/token still
        # returns one to page JavaScript: the minimum lifetime (security p295 c1 S4).
        refresh_token_validity=Duration.minutes(60),
        # The Federate attribute mapping writes email and name on every sign-in; a client without write access to a
        # mapped attribute makes that sign-in fail (see CMSUserPoolClient's write_attributes comment).
        write_attributes=cognito.ClientAttributes().with_standard_attributes(email=True, fullname=True),
    )
    # CDK omits ExplicitAuthFlows for an empty AuthFlow, and Cognito's default for an omitted value adds
    # ALLOW_USER_SRP_AUTH and ALLOW_CUSTOM_AUTH. Pin refresh-token auth only.
    client.node.default_child.add_property_override("ExplicitAuthFlows", ["ALLOW_REFRESH_TOKEN_AUTH"])
    if federate_idp is not None:
        client.node.add_dependency(federate_idp)
    return client


# 2026-09-02: _SSO_GATED_ADMIN_FORBIDDEN_STAGES + _sso_gated_admin_default()
# removed. The consumer (main_api._sso_gated_admin_enabled + the groupless→admin
# branch it gated) was deleted in the same commit — see
# issues/2026-09-02-cms-sso-gated-admin-branch-removed/. Preserving the
# fail-closed synth-time helpers with no consumer would be dead code.


# ── connectivityPlatformUrl parser (spec 2026-10-26-fleet-connectivity-panel T3.2) ──
# Shape: ``https://<id>.execute-api.<region>.amazonaws.com/<stage>[/]``.
# Group 1 = API id, group 2 = region, group 3 = stage. The region and the
# stage are needed to build the one ``execute-api:Invoke`` resource ARN that
# the main_api role is granted on; the whole URL is passed to the Lambda env
# so the handler signs the exact URL it calls. A missing / empty context
# ships no env var and no grant. A context set to anything else fails synth
# before CDK produces a template.
_CONNECTIVITY_PLATFORM_URL_RE = re.compile(
    r"^https://([a-z0-9]{1,32})\.execute-api\."
    r"([a-z]{2}(?:-[a-z]+)+-[0-9])\.amazonaws\.com"
    r"/([A-Za-z0-9_-]+)/?$"
)


def _parse_connectivity_platform_context(value) -> dict | None:
    """Parse the ``connectivityPlatformUrl`` CDK context value.

    Returns None when the context is unset / blank (the fleet connectivity
    read is intentionally off for that stage). Returns a dict carrying
    ``url``, ``api_id``, ``region`` and ``stage`` when the context is a
    well-shaped execute-api URL. Raises ``ValueError`` otherwise, before
    the template is written.
    """
    if value in (None, ""):
        return None
    if not isinstance(value, str) or value.strip() != value:
        raise ValueError(
            "connectivityPlatformUrl must be a plain string with no "
            "surrounding whitespace; the fleet connectivity route is "
            "signed to this exact value"
        )
    match = _CONNECTIVITY_PLATFORM_URL_RE.match(value)
    if match is None:
        raise ValueError(
            "connectivityPlatformUrl is malformed: expected "
            "https://<id>.execute-api.<region>.amazonaws.com/<stage>, "
            f"got {value!r}"
        )
    api_id, region, stage = match.group(1), match.group(2), match.group(3)
    return {
        "url": value.rstrip("/"),
        "api_id": api_id,
        "region": region,
        "stage": stage,
    }


# VSS 6.1 units switch time (spec 2026-12-07-vss-6-1-signal-alignment D11; security
# review g3d4b cycle 1 S1). main_api maps an unparseable value to +inf, so every
# stored value would count as old units and VSS values would be converted twice (a
# 180 kPa tire shows ~1,241 kPa). The synth refuses anything but a 13-digit epoch-ms.
_VSS_UNITS_SWITCH_MS_RE = re.compile(r"[1-9][0-9]{12}")


def _vss_units_switch_env(value) -> dict:
    """main_api env for the ``vssUnitsSwitchMs`` CDK context value.

    Unset or blank: ``{}`` (no variable, every value is VSS: a fresh deployment).
    A 13-digit epoch-ms (surrounding whitespace stripped, as the Makefile's
    ``sed`` may leave it): ``{'VSS_UNITS_SWITCH_MS': <digits>}``. Anything else,
    including a bool, ``1.765e12`` or a stray character, raises ``ValueError``
    so the deploy fails before a template is written.
    """
    if value is None:
        return {}
    if isinstance(value, bool):
        raise ValueError(f"vssUnitsSwitchMs must be a 13-digit epoch-ms value, got {value!r}")
    text = str(value).strip()
    if not text:
        return {}
    # MUTANT target (no check): returning {'VSS_UNITS_SWITCH_MS': text} for any text.
    if not _VSS_UNITS_SWITCH_MS_RE.fullmatch(text):
        raise ValueError(
            "vssUnitsSwitchMs must be a 13-digit epoch-ms value (e.g. 1800000000000); "
            f"got {value!r}. An unparseable value makes main_api convert VSS values twice."
        )
    return {'VSS_UNITS_SWITCH_MS': text}


# API stage access log (issue 2026-12-14-command-center-latency-client). Off unless
# the stage env sets API_ACCESS_LOGS=true (threaded as -c apiAccessLogs=...). The
# fields split each request's time into authorizer, integration and response time,
# and $context.integration.requestId joins a line to the Lambda's REPORT line. No
# caller identity, IP, token or claim is logged.
API_ACCESS_LOG_FORMAT = json.dumps({
    "requestId": "$context.requestId",
    "requestTimeEpoch": "$context.requestTimeEpoch",
    "httpMethod": "$context.httpMethod",
    "resourcePath": "$context.resourcePath",
    "status": "$context.status",
    "responseLength": "$context.responseLength",
    "responseLatency": "$context.responseLatency",
    "integrationLatency": "$context.integrationLatency",
    "integrationStatus": "$context.integration.status",
    "integrationRequestId": "$context.integration.requestId",
    "authorizerLatency": "$context.authorizer.latency",
    "authorizeLatency": "$context.authorize.latency",
    "authenticateLatency": "$context.authenticate.latency",
}, separators=(",", ":"))


def _api_access_logs_enabled(value) -> bool:
    """Parse the ``apiAccessLogs`` CDK context value.

    Unset, blank or ``false`` (any case, whitespace stripped): off. ``true``: on.
    Anything else raises ``ValueError`` so a typo fails synth instead of silently
    leaving the log off (or on).
    """
    if value is None or isinstance(value, bool):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("", "false"):
        return False
    if text == "true":
        return True
    raise ValueError(f"apiAccessLogs must be true or false, got {value!r}")


def _require_driver_self_guard() -> str:
    """Return the DRIVER_SELF_GUARD_ENABLED value, failing synth if a deployed
    stage would ship it disabled.

    Why this exists. The value is read from the DEPLOYING SHELL's environment. The
    canonical Make target extracts it from `config/<stage>.env` and exports it, but
    a bare `cdk deploy` does not — and the old default was a silent `'false'`. So
    any deploy path that skipped the Make target shipped a security control turned
    off, with no error and an `UPDATE_COMPLETE` stack.

    That is not hypothetical. `DRIVER_SELF_GUARD_ENABLED=true` was committed to
    `config/prod.env` on 2026-07-16 (`bd75a5c`, "closes P0 security gap"), prod was
    deployed on 2026-07-29, and the deployed Lambda still reported `false` on
    2026-08-03 — 18 days during which the fix was believed shipped and was not.
    Full account: `issues/2026-08-03-prod-driver-self-guard-inert/`.

    Raising at synth converts that silent 18-day exposure into a deploy that stops
    before it starts. Same fail-closed-at-synth pattern as
    `aspects/domain_alias_guard.py` in this repo, and as the CVX kiosk guardrail and
    `cmsKmsKeyArn` guards in the sibling repo.

    A dev stage may still deploy with the guard off; that is what
    `_GUARD_OPTIONAL_STAGES` is for.
    """
    raw = os.environ.get('DRIVER_SELF_GUARD_ENABLED', '')
    enabled = raw.strip().lower() in ('1', 'true', 'yes', 'on')
    stage = os.environ.get('DEPLOYMENT_STAGE', '').strip().lower()

    if not enabled and stage not in _GUARD_OPTIONAL_STAGES:
        raise ValueError(
            f"DRIVER_SELF_GUARD_ENABLED is {raw!r} for DEPLOYMENT_STAGE={stage!r}. "
            "Deploying this stage with the driver-self guard disabled would leave "
            "main_api unable to constrain driver-scoped tokens to the self-service "
            "allowlist — the P0 gap that sat open in prod for 18 days "
            "(issues/2026-08-03-prod-driver-self-guard-inert/).\n"
            "Fix: deploy via the canonical Make target, which exports the value "
            "from config/<stage>.env — e.g. `make prod-deploy` or `make phase1 "
            "DEPLOYMENT_STAGE=<stage>`. To deploy a bare `cdk deploy`, export it "
            "yourself: `export DRIVER_SELF_GUARD_ENABLED=true`.\n"
            f"If this genuinely is a development stage, set DEPLOYMENT_STAGE to one "
            f"of {sorted(_GUARD_OPTIONAL_STAGES)!r} — unrecognised stages fail "
            "closed on purpose."
        )
    return 'true' if enabled else 'false'


class UIStack(Stack):
    
    def __init__(self, scope: Construct, construct_id: str, 
                 storage_tables: Dict[str, dynamodb.Table] = None,
                 redis_endpoint: str = None,
                 msk_stack=None,
                 data_processing_api_endpoint: str = None,
                 cs_portal_client_override: str | None = None,
                 cs_portal_identity_provider: str | None = None,
                 ui_sign_in_label: str | None = None,
                 ui_identity_provider: str | None = None,
                 **kwargs) -> None:
        """``cs_portal_client_override`` / ``cs_portal_identity_provider``: the two CS portal sign-in settings
        app.py resolves (``stacks/cs_portal_sign_in.py``); ``None`` keeps the defaults.
        ``ui_sign_in_label`` / ``ui_identity_provider``: this UI's own sign-in button text and provider
        (``stacks/cms_ui_sign_in.py``); ``None`` gives the generic label and no provider."""
        super().__init__(scope, construct_id, **kwargs)
        
        self._data_processing_api_endpoint = data_processing_api_endpoint or ""
        self._cs_portal_client_override = cs_portal_client_override or None
        self._cs_portal_identity_provider = cs_portal_identity_provider or None
        self._ui_sign_in_label = cms_ui_sign_in.parse_label(ui_sign_in_label) or cms_ui_sign_in.DEFAULT_SIGN_IN_LABEL
        self._ui_identity_provider = cms_ui_sign_in.parse_identity_provider(ui_identity_provider)
        
        # Resolve VPC and Redis from MSK stack (single VPC architecture)
        if msk_stack:
            redis_endpoint = msk_stack.redis_endpoint
            self._data_vpc = msk_stack.vpc
            self._data_sg = msk_stack.msk_security_group
        else:
            self._data_vpc = None
            self._data_sg = None
        
        # Amazon Location Services resources
        # Provider switched from Esri → HERE on 2026-05-29 for parity with
        # prod's manually-created `cvs_location_map_test2` HERE map (see
        # issues/2026-05-29-staging-map-provider-esri-not-here/report.md).
        # Prod additionally has a legacy hand-created HERE map outside CDK;
        # the IAM unauthenticated role still allowlists that legacy map ARN
        # below for backward compatibility, but new deploys (staging) get
        # HERE tiles directly from the CDK-managed map.
        # NOTE: AWS::Location::Map, PlaceIndex, RouteCalculator do NOT support
        # in-place update of Style/DataSource AND require non-empty *_name
        # properties at the CFN schema level (CFN early validation rejects
        # change sets where these are absent — confirmed 2026-05-29 attempt).
        # Auto-generated names are therefore not an option. Approach taken
        # instead: deterministic rename with a `-here` provider-suffix so the
        # new physical names differ from the old. Different physical names →
        # CFN performs CREATE-new + DELETE-old (no name-conflict failure).
        self.map = location.CfnMap(
            self, "CMSVehicleMap",
            map_name=f"{construct_id}-vehicle-map-here",
            configuration=location.CfnMap.MapConfigurationProperty(
                style="VectorHereExplore"
            ),
            description="Map for Connected Mobility Solution vehicle tracking",
            pricing_plan="RequestBasedUsage"
        )
        
        self.place_index = location.CfnPlaceIndex(
            self, "CMSPlaceIndex",
            index_name=f"{construct_id}-place-index-here",
            data_source="Here",
            description="Place index for Connected Mobility Solution",
            pricing_plan="RequestBasedUsage"
        )
        
        # Route calculator for simulation routing
        self.route_calculator = location.CfnRouteCalculator(
            self, "CMSRouteCalculator",
            calculator_name=f"{construct_id}-route-calculator",
            data_source="Here",
            description="Route calculator for Connected Mobility Solution simulation"
        )
        self.route_calculator_name = self.route_calculator.calculator_name
        
        # Use actual table names from storage stack (with suffixes)
        # Table names — hardcoded to avoid cross-stack CloudFormation exports
        # (storage stack tables were created outside CDK for this deployment)
        storage_prefix = construct_id.replace('-ui', '-storage')
        table_names = {
            'fleets': f"{storage_prefix}-fleets",
            'vehicles': f"{storage_prefix}-vehicles",
            'trips': f"{storage_prefix}-trips",
            'telemetry': f"{storage_prefix}-telemetry",
            'safety_events': f"{storage_prefix}-safety-events",
            'maintenance_events': f"{storage_prefix}-maintenance-alerts",
            'user_preferences': f"{storage_prefix}-user-preferences",
            'dashboard_metrics_cache': f"{storage_prefix}-dashboard-metrics-cache",
            'vehicle_certificates': f"{storage_prefix}-vehicle-certificates",
            'drivers': f"{storage_prefix}-drivers",
            'service_history': f"{storage_prefix}-service-history",
            'fleet_enrollment': f"{storage_prefix}-fleet-enrollment",
            # Written by MaintenanceProcessor (threshold path) AND
            # FWTelemetryProcessor (authentic UDS path). Read by the Fleet
            # API Lambda's /api/v1/vehicles/{vehicleId}/dtcs route.
            'dtc_history': f"{storage_prefix}-dtc-history",
            # NOT under storage_prefix. Created by data_processing_stack.py:143
            # as cms-{stage}-campaigns. Every other entry in this dict is a
            # storage-stack table, which is why this one was originally missed
            # and CAMPAIGNS_TABLE_NAME shipped unwired — see
            # issues/2026-09-02-campaign-guard-queries-wrong-stage-table.
            'campaigns': f"{construct_id.replace('-ui', '')}-campaigns",
        }
        
        ws_connections_table_name = f"{storage_prefix}-ws-connections"
        vehicle_link_codes_table_name = f"{storage_prefix}-vehicle-link-codes"
        
        # Cognito User Pool
        self.user_pool = cognito.UserPool(
            self, "CMSUserPool",
            user_pool_name=f"{construct_id}-users",
            self_sign_up_enabled=self.node.try_get_context('cms.allow_self_signup') in (True, 'true', '1'),
            sign_in_aliases=cognito.SignInAliases(email=True),
            auto_verify=cognito.AutoVerifiedAttrs(email=True),
            password_policy=cognito.PasswordPolicy(
                min_length=8,
                require_lowercase=True,
                require_uppercase=True,
                require_digits=True,
                require_symbols=True
            ),
            custom_attributes={
                "fleetIds": cognito.StringAttribute(mutable=True),
                # vehicleIds already exists in the pool (added post-creation)
                # ── VSA / iOS-app schema (piggyback) ────────────────────────
                # The iOS demo personas (Samantha / Marcus / Priya) need these
                # attributes per `seed_driver_users.py`. Schema mirrors the
                # legacy CVX VSA pool
                # so this pool can replace it: one
                # CMS-deployed pool serves both Fleet Manager web users AND
                # iOS app users in any region. Closes the cross-region
                # defect surfaced by clean-deploy run 14
                # (`InvalidParameterException: Type for attribute
                # {custom:tenantId} could not be determined`).
                # Issue: issues/2026-06-04-cms-vsa-pool-id-region-aware-fallback/
                "tenantId": cognito.StringAttribute(mutable=False),
                "driverId": cognito.StringAttribute(mutable=False),
                "role": cognito.StringAttribute(mutable=True),
                "vehicleId": cognito.StringAttribute(mutable=True),
                "provisionedVia": cognito.StringAttribute(mutable=False),
                # ── DMS per-dealer grants ───────────────────────────────────
                # Consumed by the DMS accelerator's API handlers
                # (`source/handlers/auth.py::authorize_dealer_scope`) to decide
                # which dealers a caller may read. Same shape and role as
                # `fleetIds` above: a delimiter-separated list of IDs scoping an
                # otherwise group-authorized caller to specific resources.
                #
                # MUTABLE, deliberately, and NOT by analogy with
                # `provisionedVia` immediately above. Dealer grants change over
                # a user's life — reassignment, adding a second rooftop, and
                # revocation. An immutable attribute can only be written when
                # the user is CREATED (AWS: "You can only write a value to an
                # immutable attribute when you create a user"), so immutability
                # here would make regranting impossible without deleting and
                # recreating the account. `fleetIds` is mutable for the same
                # reason; `tenantId` / `driverId` / `provisionedVia` are
                # immutable because they are facts of origin, not grants.
                #
                # ONE-WAY DOOR: per AWS, custom attributes cannot be deleted or
                # renamed once created (`AddCustomAttributes`: "You can't delete
                # custom attributes after you create them"). This name is
                # permanent from first deploy. Additive-only schema changes do
                # NOT replace the pool — the CFN SchemaAttribute sub-properties
                # are "No interruption" and the CDK docs state "during a user
                # pool update, you can add new schema attributes" — but confirm
                # `cdk diff` shows an attribute add and never a Replace on the
                # pool logical id before deploying. Pool replacement would
                # delete every user in the pool.
                #
                # Spec: DMS `2026-08-26-dms-accelerator-v1` OQ2, resolved
                # 2026-08-28 to per-dealer grants. DMS-side enforcement is
                # already committed and FAILS CLOSED without this attribute:
                # absent grants deny every dealer, so deploying this is what
                # makes the DMS dealer endpoints reachable at all.
                "dealerIds": cognito.StringAttribute(mutable=True),
                # `districtIds` — DMS per-DISTRICT grants, one level up from
                # `dealerIds` above. Consumed by
                # `source/handlers/auth.py::authorize_district_scope` for the
                # `/dms/districts/{districtId}/*` reads, which previously
                # authorized the `district-manager` group and then trusted the
                # district ID in the path — any district manager could read any
                # district.
                #
                # PLURAL deliberately. A single-district claim would be cheaper
                # to reason about, but a manager covering two districts is an
                # ordinary case, and widening a claim later is a second
                # migration against an attribute that cannot be renamed.
                #
                # MUTABLE for the same reason as `dealerIds`: this is an
                # entitlement, not a fact of origin. Territory reassignment is
                # routine.
                #
                # Chosen over deriving district membership from `dealerIds`
                # (i.e. "your districts are the districts of your dealers"),
                # which needs no new attribute but makes membership implicit:
                # adding a rooftop to a district would silently shrink a
                # manager's view until someone updated their dealer grants, and
                # the symptom — data missing from a dashboard — does not look
                # like an authorization problem.
                "districtIds": cognito.StringAttribute(mutable=True),
                # ── AVX standing identity contract § 5.1 ──────────────────
                # `customerId` — resolves the owner standing on the AVX findings
                # and actions routes. Keyed on `owner_id` (CMS `sold_to`) in the
                # CVX lambda. See CVX spec `2026-09-24-avx-standing-claims-provisioning`.
                #
                # MUTABLE — irreversibly. Custom attributes cannot be removed or
                # have mutability changed once created. Mutability is required here:
                # 16 existing users must be backfilled via assign_standing_claims.py,
                # and future provisioning scripts need to write it.
                # ONE-WAY DOOR: the attribute name and mutability are permanent from
                # first deploy. See the `dealerIds` comment above for the general
                # constraint on Cognito custom attributes.
                "customerId": cognito.StringAttribute(mutable=True),
            },
            keep_original=cognito.KeepOriginalAttrs(email=True),
        )
        
        # Cognito User Pool Groups — role-based access
        cognito.CfnUserPoolGroup(
            self, "PlatformAdminGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="platform-admin",
            description="Full access to all fleets, system config, OEM connectors"
        )
        
        cognito.CfnUserPoolGroup(
            self, "FleetOperatorGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="fleet-operator",
            description="Manage own fleet vehicles, trips, telemetry, drivers"
        )
        
        cognito.CfnUserPoolGroup(
            self, "FleetViewerGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="fleet-viewer",
            description="Read-only access to own fleet dashboards"
        )

        # fleet-guest — scoped read-only for SELF-REGISTERED external users.
        #
        # Separate from fleet-viewer on purpose. Despite its name, fleet-viewer is an
        # UNSCOPED global-read role in main_api (`has_unscoped_access = is_admin or
        # is_viewer`), so assigning it to self-registered users — as spec
        # 2026-08-07-cms-account-provisioning-model originally specified — would give
        # any internet registrant read access to every fleet. fleet-guest is never
        # unscoped; it reads only the fleets in its `custom:fleetIds`, which the
        # provisioning trigger sets to a single purpose-built public demo fleet.
        #
        # See decisions.md 2026-08-10 "Phase B assigns fleet-guest, not fleet-viewer"
        # and issues/2026-08-10-cms-demo-external-exposure/.
        cognito.CfnUserPoolGroup(
            self, "FleetGuestGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="fleet-guest",
            description=(
                "Scoped read-only access to the public demo fleet only. "
                "Assigned automatically to self-registered external users."
            )
        )

        # ── DMS Dealer Management System groups ───────────────────────────────
        #
        # These seven groups are CMS Cognito declarations only. Authorization is
        # enforced server-side by the DMS API (guidance-for-dealer-management-system-
        # on-aws, source/handlers/auth.py). The UI gate in RequireGroup.tsx performs
        # a best-effort UX guard only — it is NOT the authorization boundary.
        #
        # Each description says where enforcement actually happens, to prevent the
        # same confusion that produced the fleet-viewer unscoped-read surprise
        # recorded at ui_stack.py:668 — where a UI-only flag was mistaken for backend
        # authorization. See DMS spec 2026-08-26-dms-accelerator-v1 for group semantics.
        cognito.CfnUserPoolGroup(
            self, "DmsDealerAdminGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="dealer-admin",
            description=(
                "Full access to a dealer's data. "
                "Enforced server-side by DMS API auth.py; CMS gates UI only."
            )
        )

        cognito.CfnUserPoolGroup(
            self, "DmsServiceAdvisorGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="service-advisor",
            description=(
                "Manage service lane appointments, ROs, and customer communications. "
                "Enforced server-side by DMS API auth.py; CMS gates UI only."
            )
        )

        cognito.CfnUserPoolGroup(
            self, "DmsFandIManagerGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="f-and-i-manager",
            description=(
                "Finance and insurance deal workflow access. "
                "Enforced server-side by DMS API auth.py; CMS gates UI only."
            )
        )

        cognito.CfnUserPoolGroup(
            self, "DmsDistrictManagerGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="district-manager",
            description=(
                "Cross-dealer portfolio view scoped to custom:districtIds. "
                "Enforced server-side by DMS API auth.py; CMS gates UI only."
            )
        )

        cognito.CfnUserPoolGroup(
            self, "DmsPartsManagerGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="parts-manager",
            description=(
                "Parts inventory, orders, and fitment management. "
                "Enforced server-side by DMS API auth.py; CMS gates UI only."
            )
        )

        cognito.CfnUserPoolGroup(
            self, "DmsBdcRepGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="bdc-rep",
            description=(
                "Business Development Center inbound/outbound lead handling. "
                "Enforced server-side by DMS API auth.py; CMS gates UI only."
            )
        )

        cognito.CfnUserPoolGroup(
            self, "DmsViewerGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="dms-viewer",
            description=(
                "Read-only DMS dashboard access (reports, performance). "
                "Enforced server-side by DMS API auth.py; CMS gates UI only."
            )
        )

        # dms-technician is the one inversion of the house convention above:
        # every other DMS group is enforced by the DMS API (auth.py), but
        # technician invoke access is enforced by the CMS commands Lambda
        # (services/commands/commands_lambda.py) via an active-RO predicate.
        # The description names the CMS commands Lambda explicitly so it is
        # self-documenting and does not get mistaken for a DMS-side gate.
        # Reuses custom:dealerIds (the existing pool attribute) — custom:dealershipId
        # does not exist and is NOT added here (F3, spec 2026-09-10-cms-dms-sovd).
        cognito.CfnUserPoolGroup(
            self, "DmsTechnicianGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="dms-technician",
            description=(
                "Physical-access diagnostic invoke for dealer technicians. "
                "Enforced server-side by CMS commands Lambda (commands_lambda.py); "
                "DMS gates UI only."
            )
        )

        # ── AVX standing identity groups ───────────────────────────────────────
        #
        # These two groups are declared in the CMS pool for the AVX standing
        # identity contract (CVX spec 2026-09-24-avx-standing-claims-provisioning).
        # They grant NO CMS backend access — the CMS main_api `_OPERATOR_GROUPS`
        # set is {platform-admin, fleet-operator, fleet-viewer}, and neither of
        # these groups appears there. A token whose only group is vehicle-owner or
        # fleet-driver remains outside the CMS operator path and retains CMS
        # driver-self access when custom:driverId is present.
        #
        # Authorization is enforced by the CVX lambda, not by CMS. These groups
        # serve as a second admin-set factor alongside the standing claim attribute.
        cognito.CfnUserPoolGroup(
            self, "AvxVehicleOwnerGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="vehicle-owner",
            description=(
                "AVX standing identity: vehicle owner (custom:customerId). "
                "Grants NO CMS backend access — not in _OPERATOR_GROUPS. "
                "Enforced by CVX lambda (vsa-staging-api-avx-findings/actions)."
            )
        )

        cognito.CfnUserPoolGroup(
            self, "AvxFleetDriverGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="fleet-driver",
            description=(
                "AVX standing identity: fleet driver (custom:vehicleId). "
                "Grants NO CMS backend access — not in _OPERATOR_GROUPS. "
                "Enforced by CVX lambda (vsa-staging-api-avx-findings/actions)."
            )
        )

        # ── CS maker group (spec 2026-10-05-fi-fleet-health-stage-d § G8-D3) ─
        # Declared with DeletionPolicy + UpdateReplacePolicy RETAIN so an existing
        # out-of-band group can be adopted via CloudFormation resource import
        # without replacement (AVX docs/tech.md § 4, H-G8-2).
        _cfn_pe_group = cognito.CfnUserPoolGroup(
            self, "ProductEngineerGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="product-engineer",
            description=(
                "CS product engineers: read population data, start investigations, "
                "record engineering decisions, and issue campaigns/recalls."
            ),
        )
        _cfn_pe_group.cfn_options.deletion_policy = CfnDeletionPolicy.RETAIN
        _cfn_pe_group.cfn_options.update_replace_policy = CfnDeletionPolicy.RETAIN

        # ── CS / subscriber / dispatcher groups (issue 2026-12-08-cs-groups-not-in-cdk) ─
        # These groups already exist in the staging pool outside CloudFormation; they are
        # RETAIN so the first deploy imports them (see issue deploy plan) rather than
        # recreating them — recreation drops their members.  Never let CloudFormation
        # delete or replace these groups.
        _cfn_cs_group = cognito.CfnUserPoolGroup(
            self, "ConnectedServicesGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="connected-services",
            description=(
                "Connected Services portal: CS admin data sharing, OEM campaigns and signals. "
                "Enforced server-side by the subscriptions admin handlers (_OPERATOR_GROUP), "
                "the data-processing API (_CAMPAIGN_WRITE_GROUPS, OEM tier, /signals writes) "
                "and FI population reads (MAKER_READ_GROUPS); the CS portal gates its UI on it too."
            ),
        )
        _cfn_cs_group.cfn_options.deletion_policy = CfnDeletionPolicy.RETAIN
        _cfn_cs_group.cfn_options.update_replace_policy = CfnDeletionPolicy.RETAIN

        _cfn_sub_group = cognito.CfnUserPoolGroup(
            self, "SubscriberGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="subscriber",
            description=(
                "Connected Services subscribers: their own subscriptions, "
                "records and vehicles. Enforced server-side by the subscription "
                "handlers (_SUBSCRIBER_GROUP)."
            ),
        )
        _cfn_sub_group.cfn_options.deletion_policy = CfnDeletionPolicy.RETAIN
        _cfn_sub_group.cfn_options.update_replace_policy = CfnDeletionPolicy.RETAIN

        _cfn_disp_group = cognito.CfnUserPoolGroup(
            self, "DispatcherGroup",
            user_pool_id=self.user_pool.user_pool_id,
            group_name="dispatcher",
            description=(
                "Fleet dispatcher: read-only for the fleets in custom:fleetIds. "
                "Enforced server-side by FI (_SCOPED_FLEET_GROUPS); "
                "the CMS UI shows the dispatcher nav."
            ),
        )
        _cfn_disp_group.cfn_options.deletion_policy = CfnDeletionPolicy.RETAIN
        _cfn_disp_group.cfn_options.update_replace_policy = CfnDeletionPolicy.RETAIN

        # ── OTA personas (SDV OTA v1a D19, T7.1) ──────────────────────────────
        # Enforced server-side by the OTA API (services/ota/approvals.py SW_RELEASE_MANAGER,
        # OTA_CAMPAIGN_OPERATOR; either may approve the other's request, never their own).
        # The CS portal Software screens gate their UI on them too. RETAIN: deleting a group
        # drops its members, and an approval history names people by their membership.
        for _lid, _name, _desc in (
            ("OtaSwReleaseManagerGroup", "sw-release-manager",
             "OTA release managers: register catalog versions, build bundles, publish DEV/QA, request PROD "
             "promotion, approve another person's request. Enforced server-side by the OTA API."),
            ("OtaCampaignOperatorGroup", "ota-campaign-operator",
             "OTA campaign operators: create campaigns, request start, halt, resume, cancel, approve another "
             "person's request. Enforced server-side by the OTA API."),
        ):
            _cfn_ota_group = cognito.CfnUserPoolGroup(
                self, _lid,
                user_pool_id=self.user_pool.user_pool_id,
                group_name=_name,
                description=_desc,
            )
            _cfn_ota_group.cfn_options.deletion_policy = CfnDeletionPolicy.RETAIN
            _cfn_ota_group.cfn_options.update_replace_policy = CfnDeletionPolicy.RETAIN

        # ── REGIONAL WAF on the user pool ─────────────────────────────────────
        #
        # This is a SECOND web ACL, distinct from the CLOUDFRONT-scoped one in
        # waf_stack.py, and it is the one that actually sees registration traffic.
        # Signup does not traverse CloudFront: there is no SPA signup route, the auth
        # model redirects to Cognito's own managed-login domain, and the distribution
        # has no API origin. So the CloudFront ACL's `/signup*` rate rule can never
        # match, which is how "prod has a WAF attached" went green while the endpoint
        # it named stayed unprotected. See decisions.md 2026-08-10 § "WAF is deployed
        # and attached, but the signup rate-limit rule is on the wrong surface".
        #
        # It lives inside this stack rather than in waf_stack.py because a REGIONAL web
        # ACL and its association must be in the POOL's region (us-west-2 staging /
        # us-east-1 prod), while waf_stack.py is pinned to us-east-1 for CloudFront.
        # Same region as the pool means no cross-region plumbing and no second deploy
        # phase. The association is a one-way Association -> Pool edge, so it cannot
        # recreate the trigger dependency cycle that `00eff297` fixed.
        #
        # Unconditional, matching the CloudFront ACL: this protects sign-in, which every
        # stage has, not just signup, which only Phase B turns on.
        CognitoPoolWaf(
            self,
            "CognitoPoolWaf",
            stage=os.environ.get("DEPLOYMENT_STAGE", "dev"),
            user_pool_arn=self.user_pool.user_pool_arn,
        )

        # ── Operator alert channel (provisioning triggers, Fleet Intelligence refresh) ──
        #
        # Created UNCONDITIONALLY, on every stage, even when neither trigger gate is on.
        # Two reasons: an operator can subscribe once and keep the subscription across
        # gate flips (subscription is a manual step — see docs/DEPLOYMENT.md), and a
        # topic that only appears when Phase B is enabled is a topic nobody is subscribed
        # to on the day Phase B is enabled. The Fleet Intelligence refresh alarms
        # (below, issue 2026-10-06-fi-refresh-has-no-alarm) send here too.
        #
        # Encrypted with a customer-managed key that CloudWatch may use. Until
        # 2026-10-06 it used the AWS-managed `alias/aws/sns`, whose policy cannot grant
        # cloudwatch.amazonaws.com, so every alarm action to this topic failed ("Failed
        # to execute action" in the provisioning alarm's history, 2026-09-12 to 09-18)
        # and no alarm ever reached the confirmed subscriber. Same shape as
        # FlinkAlarmsKey / SimulationAlarmsKey, which deliver: account-conditioned
        # (confused-deputy prevention), rotation on. Changing a topic's key is an
        # in-place update, so the topic name and its subscription are kept.
        #
        # No topic policy is added on purpose: `add_to_resource_policy` or
        # `enforce_ssl=True` creates an AWS::SNS::TopicPolicy that REPLACES the default
        # one, and a policy holding only the TLS Deny blocks CloudWatch from
        # publishing. The stack test fails if a policy appears without a CloudWatch
        # Allow.
        #
        # This does NOT breach the pull-only boundary in
        # ~/.kiro/steering/agentic-tiers.md: that boundary governs an agent reaching a
        # CUSTOMER, not infrastructure reaching an OPERATOR. The CVX Tier 2 close-out's
        # follow-on #14 is the cautionary case in the other direction — two alarms
        # shipped with empty AlarmActions, so an unattended failure notified nobody.
        operator_alarms_key = kms.Key(
            self, "OperatorAlarmsKey",
            alias=f"alias/{construct_id}-operator-alarms",
            description=(
                f"CMS {construct_id} operator alarms topic encryption. Grants CloudWatch "
                "the key use it needs to publish alarm notifications."
            ),
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.DESTROY,
        )
        operator_alarms_key.add_to_resource_policy(iam.PolicyStatement(
            sid="AllowCloudWatchAlarms",
            principals=[iam.ServicePrincipal("cloudwatch.amazonaws.com")],
            actions=["kms:Decrypt", "kms:GenerateDataKey*"],
            resources=["*"],  # key policies scope to their own key
            conditions={"StringEquals": {"aws:SourceAccount": self.account}},
        ))
        security_operators_topic = sns.Topic(
            self,
            "SecurityOperatorsTopic",
            topic_name=f"{construct_id}-security-operators",
            display_name=f"CMS {construct_id} operator alerts",
            master_key=operator_alarms_key,
        )
        self.security_operators_topic = security_operators_topic

        def _alarm_on_trigger_errors(
            *, construct_name: str, alarm_suffix: str, fn: lambda_.Function, why: str
        ) -> cloudwatch.Alarm:
            """Errors > 0 in a 5-minute window on a Cognito trigger Lambda.

            Any error on either trigger means sign-in or registration is broken for the
            affected users, so the threshold is zero and one datapoint is enough —
            there is no "acceptable rate" of failed authentication.

            `treat_missing_data=NOT_BREACHING`: no invocations is the normal state on a
            quiet demo stage, and Errors=0 is a valid non-alarm state.
            """
            alarm = cloudwatch.Alarm(
                self,
                construct_name,
                alarm_name=f"{construct_id}-{alarm_suffix}",
                alarm_description=why,
                metric=fn.metric_errors(
                    period=Duration.minutes(5), statistic="Sum"
                ),
                threshold=0,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD
                ),
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            alarm.add_alarm_action(cw_actions.SnsAction(security_operators_topic))
            alarm.add_ok_action(cw_actions.SnsAction(security_operators_topic))
            return alarm

        # ── Provisioning Lambda (opt-in: cms.enable_internal_auto_provisioning) ──
        #
        # Creates ONE Lambda bound to TWO trigger slots — see decisions.md
        # 2026-08-10 "Phase A wires BOTH post-confirmation and post-authentication"
        # for the full rationale (post-authentication is the only trigger that fires
        # for an already-existing federated user's sign-in; post-confirmation is the
        # only trigger that fires on a brand-new user's *first* federated sign-in).
        #
        # A Cognito pool accepts exactly one function per trigger operation:
        #   - add_trigger(POST_CONFIRMATION, fn)   → provisioning path
        #   - add_trigger(POST_AUTHENTICATION, fn) → reassertion path
        # Phase B MUST NOT bind a second function to POST_CONFIRMATION — it would
        # silently overwrite this one. Phase B activates the external-signup branch
        # by setting EXTERNAL_SELF_SIGNUP_GROUP in this function's environment.
        #
        # IAM scope: pool ARN only — never "*".  TWO actions required:
        #   AdminAddUserToGroup         — assign the configured group (idempotent: Cognito
        #                                 no-ops for a user already in the group, so no
        #                                 separate membership check is needed)
        #   AdminUpdateUserAttributes   — write custom:fleetIds on the EXTERNAL signup path
        #                                 only.  It does NOT write custom:provisionedVia:
        #                                 that attribute is immutable, the write could never
        #                                 succeed, and failing closed on it took prod
        #                                 sign-in down on 2026-08-11.  See
        #                                 issues/2026-08-11-phase-a-trigger-immutable-
        #                                 attribute-signin-outage/.
        #
        # AdminListGroupsForUser was granted here until 2026-08-11 and removed as unused —
        # the handler never called it, because AdminAddUserToGroup is already idempotent.
        #
        # Gated on context so customers who do not need Federate auto-provisioning
        # get a zero-footprint default (Must-Have 8 in spec.md).
        enable_provisioning = self.node.try_get_context(
            "cms.enable_internal_auto_provisioning"
        ) in (True, "true", "1")

        # Phase B gate. Guest scoping is validated at synth so a misconfigured
        # external-signup deploy fails closed rather than either granting unscoped
        # read (fleet-viewer) or producing usable-nothing accounts (no fleet scope).
        enable_external_signup = self.node.try_get_context(
            "cms.enable_external_self_signup"
        ) in (True, "true", "1")
        _require_external_signup_config(
            stage_name=os.environ.get("DEPLOYMENT_STAGE", ""),
            enable_external_signup=enable_external_signup,
            external_group=os.environ.get("EXTERNAL_SELF_SIGNUP_GROUP", ""),
            external_fleet_ids=os.environ.get("EXTERNAL_SELF_SIGNUP_FLEET_IDS", ""),
        )

        # The four-blocker Phase B gate. Refuses to synthesise a prod stack that opens
        # public registration while any precondition is unverified: no WAF, fail-open
        # authz unpatched in the source tree, the signup flag not deliberately set, or
        # the brand/PII audit still open.
        #
        # This call was MISSING until 2026-08-11. The guard was authored in Group 2 with
        # 33 passing tests and imported by nobody, so `cdk synth cms-prod-ui
        # -c cms.enable_external_self_signup=true` succeeded — the exact condition
        # Group 8's assertion (4) exists to detect, and the second time in this spec that
        # a tested guard turned out to have no call site (the first was the Makefile
        # context translation, security-review Cycle 1 Suggestion 3). A guard with no
        # caller is indistinguishable from no guard, and it is worse, because its test
        # suite reports green.
        #
        # Called only when external signup is REQUESTED. The guard fails closed on an
        # unrecognised stage regardless of flags, which is right when someone is asking
        # for Phase B but would break synth for a customer using a stage name of their
        # own ("qa") while enabling nothing. The repo-state helpers are likewise only
        # evaluated on that path, so a routine synth does no filesystem greps.
        #
        # NOTE: decisions.md 2026-08-10 records a FIFTH precondition — the app client's
        # `write_attributes` must not expose authorization-bearing custom attributes.
        # That is satisfied in code as of 2026-08-10 (commit 2dab2dca) and asserted by
        # stacks/test_client_write_attributes.py, but it is not a parameter of this
        # guard's signature. Adding it here is a follow-on.
        # Runs UNCONDITIONALLY, unlike the guard below. The misconfiguration it catches —
        # pool signup enabled with no provisioning wiring behind it — is by definition a
        # state where enable_external_signup is False, so a guard gated on that flag could
        # never see it. That asymmetry was security-review Cycle 1 Suggestion 4.
        _require_signup_flag_coupled(
            stage_name=os.environ.get("DEPLOYMENT_STAGE", ""),
            signup_flag=self.node.try_get_context("cms.allow_self_signup")
            in (True, "true", "1"),
            enable_external_signup=enable_external_signup,
        )

        if enable_external_signup:
            _require_provisioning_guards(
                stage_name=os.environ.get("DEPLOYMENT_STAGE", ""),
                enable_internal_auto=enable_provisioning,
                enable_external_signup=True,
                # Same context key the CloudFront distribution reads further down.
                waf_acl_arn=(self.node.try_get_context("wafWebAclArn") or "").strip(),
                fail_open_authz_patched=_grep_fail_open_patched(),
                signup_flag=self.node.try_get_context("cms.allow_self_signup")
                in (True, "true", "1"),
                brand_audit_closed=_check_brand_audit_summary(),
            )

        if enable_provisioning or enable_external_signup:
            # The provisioning Lambda serves BOTH gates, and either one alone needs it:
            #   - Phase A (enable_provisioning) needs POST_CONFIRMATION for a federated
            #     user's first sign-in AND POST_AUTHENTICATION to reassert on later ones.
            #   - Phase B (enable_external_signup) needs POST_CONFIRMATION to assign the
            #     scoped guest group after a self-registration is confirmed.
            # A pool accepts exactly one function per trigger operation, so Phase B must
            # activate the same function's external branch rather than bind its own —
            # binding a second POST_CONFIRMATION would silently overwrite Phase A's.
            # Phase-B-only is a legitimate customer configuration: the function is then
            # created and bound to POST_CONFIRMATION alone, since reassertion is Phase A's
            # concern. See decisions.md 2026-08-10.
            #
            # Fail closed at synth if the INTERNAL gate is on but its identity config is
            # incomplete. Without this, the trigger deploys and silently no-ops on
            # every federated sign-in, leaving each new user groupless — a lockout
            # or an unintended platform-admin depending on whether the fail-open
            # authz fix is deployed. See security-review.md Cycle 1 Suggestion 2.
            # (The EXTERNAL gate has its own guard, _require_external_signup_config,
            # called unconditionally above.)
            if enable_provisioning:
                _require_internal_provisioning_config(
                    stage_name=os.environ.get("DEPLOYMENT_STAGE", ""),
                    enable_internal_auto=True,
                    idp_provider_name=os.environ.get("INTERNAL_IDP_PROVIDER_NAME", ""),
                    auto_assign_group=os.environ.get("INTERNAL_AUTO_ASSIGN_GROUP", ""),
                    # Explicit acknowledgement required to auto-assign an UNSCOPED read
                    # group to everyone the IdP authenticates. See security-review.md
                    # Cycle 1 Suggestion 5.
                    allow_unscoped_read_group=os.environ.get(
                        "INTERNAL_ALLOW_UNSCOPED_READ_GROUP", ""
                    ).strip().lower() in ("true", "1"),
                )

            # Explicit log group with bounded retention — matches the
            # demo_password_setter pattern above:
            # - RetentionDays.ONE_WEEK limits blast radius if a future edit
            #   accidentally logs sensitive data.
            # - Deterministic log-group name ties CloudWatch searches to stage.
            provisioning_logs = logs.LogGroup(
                self,
                "ProvisioningLambdaLogs",
                log_group_name=f"/aws/lambda/{construct_id}-provisioning",
                retention=logs.RetentionDays.ONE_WEEK,
            )

            # IAM execution role — principle of least privilege per spec § IAM.
            # Resource is the pool ARN, never "*".  Group 5's security reviewer
            # will fail any "*" resource on these Cognito admin actions.
            #
            # The Cognito policy is attached as a SEPARATE iam.Policy below rather than
            # passed as `inline_policies=` here. That is a CloudFormation dependency
            # requirement, not style:
            #
            #   inline_policies puts the pool ARN INSIDE the Role resource, giving
            #   Role -> Pool. The function depends on its Role, and add_trigger() makes
            #   the Pool depend on the function's ARN. So
            #       Pool -> Function -> Role -> Pool
            #   is a cycle, and CloudFormation refuses the changeset. Observed twice on
            #   the 2026-08-10 staging deploy, reported as a ~80-resource cycle.
            #
            #   A standalone Policy is its own resource that nothing else depends on:
            #       Pool -> Function -> Role,  Policy -> {Role, Pool}
            #   which is acyclic while keeping the grant scoped to the single pool ARN.
            #
            # Do not fold this back into inline_policies.
            provisioning_role = iam.Role(
                self,
                "ProvisioningLambdaRole",
                assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
                description=(
                    "Execution role for the CMS provisioning trigger Lambda. "
                    "Grants pool-scoped Cognito admin actions for group assignment."
                ),
                managed_policies=[
                    iam.ManagedPolicy.from_aws_managed_policy_name(
                        "service-role/AWSLambdaBasicExecutionRole"
                    ),
                ],
            )
            provisioning_role.attach_inline_policy(
                iam.Policy(
                    self,
                    "ProvisioningLambdaCognitoPolicy",
                    statements=[
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=[
                                "cognito-idp:AdminAddUserToGroup",
                                "cognito-idp:AdminUpdateUserAttributes",
                            ],
                            # Scoped to the pool ARN — not "*".
                            resources=[self.user_pool.user_pool_arn],
                        )
                    ],
                )
            )

            # Lambda function — one function, two trigger slots.
            # Runtime: PYTHON_3_13 (matches handler.py's spec constraint:
            # "Python 3.13 runtime, no C-extension deps").
            # Code: from_asset pointing at the provisioning package created in
            # Group 3 of this spec.
            # Env vars: all per spec.md § "Runtime environment variables per
            # trigger"; no Amazon-specific values in source — those live in
            # publish-excluded deployment/config/{staging,prod}.env.
            provisioning_lambda = lambda_.Function(
                self,
                "ProvisioningLambda",
                runtime=lambda_.Runtime.PYTHON_3_13,
                handler="handler.handler",
                code=lambda_.Code.from_asset(
                    "lambdas/cognito_triggers/provisioning"
                ),
                role=provisioning_role,
                log_group=provisioning_logs,
                timeout=Duration.seconds(10),
                memory_size=256,
                environment={
                    # USER_POOL_ID is deliberately NOT passed here.
                    #
                    # Doing so creates a CloudFormation CIRCULAR DEPENDENCY that fails
                    # changeset creation: `Ref CMSUserPool` in this function's env is a
                    # Function -> Pool edge, while add_trigger() below puts the
                    # function's ARN in the pool's LambdaConfig, a Pool -> Function
                    # edge. Observed 2026-08-10 on the staging deploy — CFN reported a
                    # cycle spanning ~80 resources, which is what a Cognito
                    # trigger-plus-pool-id-in-env pair looks like from the far side.
                    #
                    # It is also unnecessary. `userPoolId` is a COMMON parameter on
                    # every Cognito trigger event (verified in the AWS docs during
                    # Group 1 research), and handler.py:252 already reads
                    # `event.get("userPoolId", ...)` first. The env var was added as
                    # "belt-and-braces" and the braces broke the deploy.
                    #
                    # Do not re-add it. The IAM policy may still reference the pool ARN
                    # because role policies are separate resources — the cycle comes
                    # specifically from the FUNCTION referencing the pool.
                    #
                    # INTERNAL_IDP_PROVIDER_NAME and INTERNAL_AUTO_ASSIGN_GROUP
                    # live in publish-excluded config/{stage}.env; the Make target
                    # exports them before cdk deploy.  Use os.environ.get with ""
                    # default so offline synth does not raise.
                    "INTERNAL_IDP_PROVIDER_NAME": os.environ.get(
                        "INTERNAL_IDP_PROVIDER_NAME", ""
                    ),
                    "INTERNAL_AUTO_ASSIGN_GROUP": os.environ.get(
                        "INTERNAL_AUTO_ASSIGN_GROUP", ""
                    ),
                    # INTERNAL_ALLOWED_EMAIL_DOMAINS is optional (belt-and-braces
                    # for shared IdPs).  Amazon does not set it; defaults to "".
                    "INTERNAL_ALLOWED_EMAIL_DOMAINS": os.environ.get(
                        "INTERNAL_ALLOWED_EMAIL_DOMAINS", ""
                    ),
                    # EXTERNAL_SELF_SIGNUP_GROUP is absent during Phase-A-only
                    # operation, making case (ii) unreachable until Phase B
                    # activates it.  Set by Phase B's wiring task.
                    "EXTERNAL_SELF_SIGNUP_GROUP": os.environ.get(
                        "EXTERNAL_SELF_SIGNUP_GROUP", ""
                    ),
                    # Fleet(s) a self-registered external user is scoped to. Required
                    # for fleet-guest to see anything: the group is scoped, so an
                    # empty value yields a usable-nothing account. See decisions.md
                    # 2026-08-10 "Phase B assigns fleet-guest, not fleet-viewer".
                    "EXTERNAL_SELF_SIGNUP_FLEET_IDS": os.environ.get(
                        "EXTERNAL_SELF_SIGNUP_FLEET_IDS", ""
                    ),
                    # App clients whose sign-ins get no group (comma-separated client IDs),
                    # e.g. a docs review site that shares this pool but grants no portal
                    # access. Empty = every client provisioned. publish-excluded config.
                    # issues/2026-12-17-docs-review-signins-become-cms-admins/
                    "AUTO_ASSIGN_SKIP_CLIENT_IDS": os.environ.get(
                        "AUTO_ASSIGN_SKIP_CLIENT_IDS", ""
                    ),
                },
            )

            # Bind the single function to BOTH trigger slots.
            # POST_CONFIRMATION — provisioning path: fires on a federated user's
            #   first sign-in (PreSignUp → PostConfirmation → PreTokenGeneration).
            # POST_AUTHENTICATION — reassertion path: fires on every subsequent
            #   sign-in (PreAuthentication → PostAuthentication → PreTokenGeneration).
            # Both are needed; neither alone covers all cases.
            # add_trigger() also grants cognito.amazonaws.com the lambda:InvokeFunction
            # permission automatically (CDK adds the resource policy entry).
            self.user_pool.add_trigger(
                cognito.UserPoolOperation.POST_CONFIRMATION,
                provisioning_lambda,
            )
            # POST_AUTHENTICATION is Phase A's reassertion path only. A Phase-B-only
            # deploy does not bind it: there is no federated identity to reassert, and
            # binding it would run the handler on every password sign-in for no reason.
            if enable_provisioning:
                self.user_pool.add_trigger(
                    cognito.UserPoolOperation.POST_AUTHENTICATION,
                    provisioning_lambda,
                )

            # One Errors alarm covers both trigger slots, because the function is one
            # function. The Errors metric does not distinguish trigger source, and for v1
            # that is sufficient: either path failing means sign-in is broken, so the
            # response is the same. Per-path attribution would need a log-based metric on
            # the handler's structured `event_source` field — a follow-on, not a v1 gap.
            _alarm_on_trigger_errors(
                construct_name="ProvisioningErrorsAlarm",
                alarm_suffix="provisioning-errors",
                fn=provisioning_lambda,
                why=(
                    "Cognito provisioning trigger failed. Federated users are not "
                    "receiving their group, so new sign-ins land groupless — which is a "
                    "lockout on every main_api route. Check the Lambda logs."
                ),
            )

        # ── Pre-sign-up denylist Lambda (Phase B: cms.enable_external_self_signup) ──
        #
        # Refuses self-registration from disposable-mailbox providers. This is the
        # control that would have stopped the three inbox.testmail.app accounts found
        # holding privilege in the prod pool on 2026-08-07, two of them with explicit
        # platform-admin.
        #
        # IAM is CloudWatch Logs ONLY. The handler makes no Cognito calls — it either
        # returns the event or raises — so granting it Cognito admin actions would be
        # privilege for its own sake on a function reachable by every registration.
        #
        # The pool has exactly ONE pre-sign-up slot, shared by self-registration,
        # first federated sign-in (PreSignUp_ExternalProvider) and operator account
        # creation (PreSignUp_AdminCreateUser). The handler checks triggerSource before
        # parsing anything, so the latter two pass through untouched; that behaviour is
        # test-enforced in the handler's own suite because a denylist applied to all
        # three is a self-inflicted lockout no denial-path test would notice.
        if enable_external_signup:
            pre_sign_up_logs = logs.LogGroup(
                self,
                "PreSignUpLambdaLogs",
                log_group_name=f"/aws/lambda/{construct_id}-pre-signup",
                retention=logs.RetentionDays.ONE_WEEK,
            )
            pre_sign_up_lambda = lambda_.Function(
                self,
                "PreSignUpLambda",
                runtime=lambda_.Runtime.PYTHON_3_13,
                handler="handler.handler",
                code=lambda_.Code.from_asset("lambdas/cognito_triggers/pre_sign_up"),
                log_group=pre_sign_up_logs,
                # stdlib-only, no network calls; 5s is generous for a set lookup.
                timeout=Duration.seconds(5),
                memory_size=128,
                # No environment: the denylist is bundled with the code so the trigger
                # never depends on another service being reachable at signup time.
            )
            self.user_pool.add_trigger(
                cognito.UserPoolOperation.PRE_SIGN_UP,
                pre_sign_up_lambda,
            )

            # Errors here are MORE urgent than they look: this one slot serves
            # self-registration AND first federated sign-in AND admin account creation,
            # so a failure blocks all three at once.
            _alarm_on_trigger_errors(
                construct_name="PreSignUpErrorsAlarm",
                alarm_suffix="pre-signup-errors",
                fn=pre_sign_up_lambda,
                why=(
                    "Cognito pre-sign-up trigger failed. This slot also serves first "
                    "federated sign-in and admin account creation, so registration, "
                    "employee federation and operator provisioning are all blocked."
                ),
            )

            # Denial volume — informational, not a failure signal. A handful of denials
            # is the control working; a spike is someone enumerating the denylist or
            # scripting registrations.
            #
            # The filter matches a bare token, NOT a JSON path. Metric filters read the
            # raw log event, and the Python runtime's default text format prefixes logger
            # output with `[LEVEL]\t<time>\t<request-id>\t`, so `{ $.outcome = "denied" }`
            # would depend on an assumption about log formatting that has not been
            # observed. `handler._DENIAL_METRIC_TOKEN` is pinned by a test on both its
            # value and its shape, because if it drifts this alarm goes quiet while
            # continuing to report OK.
            denial_metric_namespace = f"CMS/{construct_id}/Provisioning"
            logs.MetricFilter(
                self,
                "PreSignUpDenialsMetricFilter",
                log_group=pre_sign_up_logs,
                filter_name=f"{construct_id}-pre-signup-denials",
                filter_pattern=logs.FilterPattern.all_terms("presignup_denied"),
                metric_namespace=denial_metric_namespace,
                metric_name="PreSignUpDenials",
                metric_value="1",
                # Emit 0 when nothing matches, so the alarm has data to evaluate rather
                # than sitting in INSUFFICIENT_DATA on a quiet stage.
                default_value=0,
            )
            denials_alarm = cloudwatch.Alarm(
                self,
                "PreSignUpDenialsAlarm",
                alarm_name=f"{construct_id}-pre-signup-denials",
                alarm_description=(
                    "More than 100 registrations denied by the disposable-mailbox "
                    "denylist in 5 minutes. Informational: expected to be a trickle, so "
                    "a spike suggests scripted signups or denylist enumeration."
                ),
                metric=cloudwatch.Metric(
                    namespace=denial_metric_namespace,
                    metric_name="PreSignUpDenials",
                    period=Duration.minutes(5),
                    statistic="Sum",
                ),
                threshold=100,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD
                ),
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            denials_alarm.add_alarm_action(
                cw_actions.SnsAction(security_operators_topic)
            )

        # User Pool Client
        # Build the identity provider list dynamically so Federate is only
        # wired in when the env vars to create the IdP above are set.
        # ── Identity providers the app client may use ─────────────────────────
        #
        # TWO INDEPENDENT CONCERNS, deliberately decoupled after the 2026-08-11 prod
        # outage (issues/2026-08-11-prod-federate-client-config-reset/):
        #
        #   CREATING an IdP on the pool  needs FEDERATE_CLIENT_ID + _SECRET.
        #   PERMITTING an existing IdP for the client needs only its NAME.
        #
        # Conflating them is what broke prod. The AmazonFederate provider had been
        # created out of band on 2026-04-27 and was never in the template, while the
        # client's IdP list was computed from the two credential env vars — which live
        # in no config file and no secret, so they are absent on any normal deploy.
        # The template therefore always described a client WITHOUT Federate, and the
        # only reason prod worked is that no client-touching deploy had happened since
        # the manual setup. The `write_attributes` change forced one, CloudFormation
        # enforced template state, and all 9 platform-admins lost Federate sign-in.
        #
        # CLIENT_EXTRA_IDPS (comma-separated provider names, publish-excluded stage
        # config) permits providers that already exist on the pool, whether this stack
        # created them or not. It must NOT be gated on the credentials.
        idp_list = [cognito.UserPoolClientIdentityProvider.COGNITO]
        # FEDERATE_CLIENT_ID + FEDERATE_OIDC_SECRET_ID, never the secret itself: the
        # template carries a Secrets Manager reference (stacks/federate_oidc.py,
        # issues/2026-12-08-federate-secret-in-ui-template/).
        _federate_settings = federate_oidc_settings(os.environ)
        _federate_creds_present = _federate_settings is not None
        if _federate_creds_present:
            idp_list.append(cognito.UserPoolClientIdentityProvider.custom("AmazonFederate"))
        # `cognito-only` is a sentinel meaning "this stage deliberately has no federated
        # provider", not a provider name. It must be skipped HERE as well as in the guard:
        # an earlier revision skipped it only in the guard, and staging synthesised
        # `SupportedIdentityProviders: ['COGNITO', 'cognito-only']` — a client permitting a
        # provider that does not exist, which is the same broken-sign-in outcome this whole
        # change exists to prevent, reintroduced by the fix for it. Caught by asserting on
        # the synthesised template rather than trusting the edit.
        _extra_raw = [p.strip() for p in os.environ.get("CLIENT_EXTRA_IDPS", "").split(",")]
        _cognito_only = [p.lower() for p in _extra_raw if p] == ["cognito-only"]
        for _extra in ([] if _cognito_only else _extra_raw):
            if not _extra or _extra.upper() == "COGNITO":
                continue
            if _extra == "AmazonFederate" and _federate_creds_present:
                continue  # already added above; a duplicate entry fails at deploy
            idp_list.append(cognito.UserPoolClientIdentityProvider.custom(_extra))

        # ── OAuth callback URLs ───────────────────────────────────────────────
        #
        # Leaving `o_auth` unset does NOT mean "no OAuth config": aws-cdk-lib enables
        # the authorization-code and implicit flows and supplies a PLACEHOLDER callback
        # of `https://example.com`. That placeholder was the second half of the same
        # outage — the SPA sends `${window.location.origin}/auth/callback`
        # (SimpleAuthProvider.tsx:386), which Cognito rejected because it was not in
        # the allowlist.
        #
        # Derived from the custom-domain context rather than a new config key, so it
        # cannot drift from the domain the SPA is actually served on. When no custom
        # domain is configured (dev), the CDK default stands and the guard below
        # exempts dev stages.
        _ui_domain = (self.node.try_get_context("uiCustomDomain") or "").strip()

        # ── External-UI callback-URL registry ────────────────────────────────────
        #
        # Each entry in EXTERNAL_UI_CALLBACK_CONTEXT_KEYS names a CDK context key
        # whose value is the https:// origin of a frontend that shares this pool.
        # When set, its /auth/callback and / URLs are appended to the UserPoolClient.
        # When unset (the default), the client properties are byte-identical to before
        # this registry existed — which is what keeps
        # `test_client_idp_config.py::test_staging_still_gets_a_real_callback` passing.
        #
        # See EXTERNAL_UI_CALLBACK_CONTEXT_KEYS (module-level) for the canonical list
        # and the instructions for onboarding a new frontend. Do NOT add a new
        # if-block here — add one line to the registry instead.
        _external_origins: list[str] = []
        for _ctx_key in EXTERNAL_UI_CALLBACK_CONTEXT_KEYS:
            _origin = (self.node.try_get_context(_ctx_key) or "").strip().rstrip("/")
            if not _origin:
                continue
            if not _origin.startswith("https://"):
                # Fail closed — an http:// or bare-host value would register a
                # non-TLS redirect target on a client that carries real tokens.
                raise ValueError(
                    f"{_ctx_key} must be an https:// origin "
                    f"(got {_origin!r})"
                )
            _external_origins.append(_origin)

        _oauth_kwargs = {}
        if _ui_domain:
            _callback_urls = [f"https://{_ui_domain}/auth/callback"]
            _logout_urls = [f"https://{_ui_domain}/"]
            for _ext_origin in _external_origins:
                _callback_urls.append(f"{_ext_origin}/auth/callback")
                _logout_urls.append(f"{_ext_origin}/")
            _oauth_kwargs["o_auth"] = cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True, implicit_code_grant=True),
                scopes=[
                    cognito.OAuthScope.OPENID,
                    cognito.OAuthScope.EMAIL,
                    cognito.OAuthScope.PROFILE,
                    cognito.OAuthScope.PHONE,
                    cognito.OAuthScope.COGNITO_ADMIN,
                ],
                callback_urls=_callback_urls,
                logout_urls=_logout_urls,
            )

        _require_client_idp_config(
            stage_name=os.environ.get("DEPLOYMENT_STAGE", ""),
            ui_custom_domain=_ui_domain,
            extra_idps=os.environ.get("CLIENT_EXTRA_IDPS", ""),
            federate_creds_present=_federate_creds_present,
        )

        self.user_pool_client = cognito.UserPoolClient(
            self, "CMSUserPoolClient",
            user_pool=self.user_pool,
            generate_secret=False,
            auth_flows=cognito.AuthFlow(
                user_password=True,
                user_srp=True
            ),
            supported_identity_providers=idp_list,
            **_oauth_kwargs,
            # ── Client write allowlist — blocks custom-attribute injection ────
            #
            # WITHOUT this, a SELF-REGISTERED user can set any custom attribute in
            # their own SignUp call and it PERSISTS. Verified empirically against
            # live staging Cognito on 2026-08-10: a SignUp passing
            # `custom:driverId=INJECTED-DRIVER-1` was accepted and the value was
            # readable on the resulting user.
            #
            # That matters because `custom:driverId` is an AUTHORIZATION INPUT —
            # main_api's `_classify_driver_self` grants driver-scoped access on the
            # strength of it. So a stranger registering through Phase B could obtain
            # driver-self access with NO group at all, routing around `fleet-guest`
            # and every group-based control in this spec.
            #
            # Note the AWS docs' `WriteAttributes` text describes ACCESS-TOKEN writes
            # ("after your user authenticates ... their access token authorizes them
            # to set or modify their own attribute value"), and says the unset default
            # is "the Standard attributes". Both are true and neither covers SignUp,
            # which happens BEFORE authentication — which is why this had to be tested
            # against the service rather than reasoned from the documentation.
            #
            # `email` and `fullname` (the `name` attribute) are REQUIRED here, not
            # optional: the AmazonFederate IdP maps `email` -> EMAIL and
            # `name` -> GIVEN_NAME, and the docs are explicit that a client lacking
            # write access to a mapped attribute makes Cognito THROW when it updates
            # that attribute on IdP sign-in. Omitting them would break Federate
            # sign-in for all 9 prod platform-admins.
            #
            # No custom attributes are listed, deliberately. Nothing in the web or iOS
            # client writes attributes with a user token (grepped 2026-08-10), and every
            # legitimate custom-attribute write in this system is server-side via
            # `AdminUpdateUserAttributes` — the provisioning trigger, the seed scripts,
            # and the de-privilege script — none of which is governed by this allowlist.
            #
            # Do not add a custom attribute here without re-checking whether it feeds
            # an authorization decision.
            write_attributes=cognito.ClientAttributes().with_standard_attributes(
                email=True,
                fullname=True,
            ),
        )

        CfnOutput(self, 'UserPoolArnExport',
                  value=self.user_pool.user_pool_arn,
                  export_name=f'{construct_id}-user-pool-arn',
                  description='User Pool ARN for cross-stack import by simulation/commands stacks')

        # Hosted UI domain (Cognito-provided subdomain under amazoncognito.com).
        # OPT-IN — only created when COGNITO_DOMAIN_PREFIX is explicitly set
        # (or when Federate IdP env vars are set, since Federate needs the
        # Hosted UI domain to redirect to).
        #
        # The name is globally unique per region. Set COGNITO_DOMAIN_PREFIX to
        # a value that's unlikely to collide (e.g. <org>-<stage>-<region>-cms).
        # If another account in the same region already registered this prefix,
        # deploy will fail at early validation. Change the prefix and retry.
        #
        # NOTE: The Federate OIDC IdP (if used) only redirects back to URIs
        # that are on its allowlist. If you change the prefix after Federate
        # is wired up, request the new URI be added to the Federate allowlist
        # before users try to SSO.
        #
        # Why this isn't created by default: this CDK ships to customers who
        # deploy under their own accounts. Baking a specific prefix in means
        # the first customer to deploy "wins" the name and all subsequent
        # deploys collide. Customers opt in by setting the env var.
        cognito_domain_prefix = os.environ.get("COGNITO_DOMAIN_PREFIX", "").strip()

        # Amazon Federate OIDC IdP (opt-in via env vars).
        # When the Federate team provisions a Cognito-integrated client in
        # their self-service portal, they give you:
        #   - client_id (e.g. 'cms-demo-cognito')
        #   - client_secret
        #   - issuer (e.g. 'https://idp-integ.federate.amazon.com' for integ,
        #              or https://idp.federate.amazon.com for prod)
        # Store all three in a Secrets Manager secret ({"client_id",
        # "client_secret", "oidc_issuer"}) and set FEDERATE_OIDC_SECRET_ID to its
        # name; the deploy recipes then set FEDERATE_CLIENT_ID, FEDERATE_ISSUER and
        # FEDERATE_OIDC_SECRET_VERSION_ID. The template carries a dynamic reference
        # to the secret, never its value (stacks/federate_oidc.py). The Federate
        # team must also allowlist {cognito_domain}/oauth2/idpresponse.
        federate_enabled = _federate_settings is not None

        # Federate requires the Hosted UI domain for its OAuth2 redirect, so
        # if the operator enabled Federate without setting a domain prefix,
        # that's a config error — fail loudly rather than silently.
        if federate_enabled and not cognito_domain_prefix:
            raise ValueError(
                "FEDERATE_CLIENT_ID/FEDERATE_OIDC_SECRET_ID are set but "
                "COGNITO_DOMAIN_PREFIX is not. Federate requires a Cognito "
                "Hosted UI domain for its OAuth2 redirect. Set "
                "COGNITO_DOMAIN_PREFIX to a unique prefix (e.g. "
                "'<org>-<stage>-cms') and redeploy."
            )

        if cognito_domain_prefix:
            self.user_pool_domain = cognito.UserPoolDomain(
                self, "CMSUserPoolDomain",
                user_pool=self.user_pool,
                cognito_domain=cognito.CognitoDomainOptions(
                    domain_prefix=cognito_domain_prefix
                ),
            )
            CfnOutput(
                self, "CognitoHostedUIDomain",
                value=f"{cognito_domain_prefix}.auth.{self.region}.amazoncognito.com",
                description="Cognito Hosted UI domain - used for Federate / OAuth2 flows",
                export_name=f"{construct_id}-cognito-domain"
            )

        if federate_enabled:
            self.federate_idp = cognito.CfnUserPoolIdentityProvider(
                self, "AmazonFederateIdP",
                user_pool_id=self.user_pool.user_pool_id,
                provider_name="AmazonFederate",
                provider_type="OIDC",
                provider_details={
                    "client_id": _federate_settings.client_id,
                    # A {{resolve:secretsmanager:...}} reference, not the secret.
                    "client_secret": client_secret_reference(_federate_settings),
                    "oidc_issuer": _federate_settings.issuer,
                    "authorize_scopes": "openid email profile",
                    "attributes_request_method": "GET",
                    "attributes_url_add_attributes": "false",
                },
                attribute_mapping={
                    "email": "EMAIL",
                    "name": "GIVEN_NAME",
                    "username": "sub",
                },
            )
            # User pool client must depend on the IdP so CFN creates it first
            self.user_pool_client.node.add_dependency(self.federate_idp)

        # ── Connected Services portal: its own Federate-only app client ─────────
        #
        # Spec .kiro/specs/2026-12-14-cs-portal-federate-client/ (user yes 2026-12-14).
        # The portal used to sign in with CMSUserPoolClient, which also allows
        # password and SRP sign-in (pool MFA off), and the OTA admin routes trust
        # whatever client the portal uses (OTA_USER_CLIENT_ID). This client allows
        # only the Hosted UI code grant through AmazonFederate, on the portal origin.
        #
        # Built only when the stage has both the portal origin and the Federate
        # provider; otherwise the portal keeps CMSUserPoolClient (a customer deploy
        # without Federate still needs password sign-in). Either way the export
        # below names the client the portal and the OTA user routes must share.
        #
        # The provider is a deploy setting (CS_PORTAL_IDENTITY_PROVIDER, default the
        # provider this stack creates). The client may only name a provider CMSUserPoolClient
        # permits: the one this stack creates from the Federate settings, or one
        # listed in CLIENT_EXTRA_IDPS. A setting naming anything else fails synth
        # when the synth knows its providers; with none (cognito-only) there is no
        # portal client, as before.
        _portal_idp = self._cs_portal_identity_provider or CS_PORTAL_DEFAULT_IDP
        _portal_idp_permitted = (
            (_portal_idp == CS_PORTAL_DEFAULT_IDP and _federate_creds_present)
            or (not _cognito_only and _portal_idp in _extra_raw)
        )
        _synth_has_federated_idp = _federate_creds_present or any(
            p and p.upper() != "COGNITO" for p in ([] if _cognito_only else _extra_raw))
        if self._cs_portal_identity_provider and not _portal_idp_permitted and _synth_has_federated_idp:
            raise ValueError(
                f"CS_PORTAL_IDENTITY_PROVIDER={_portal_idp!r} is not a provider CMSUserPoolClient permits: "
                "add it to CLIENT_EXTRA_IDPS (it must already exist on the pool), or set the name the pool uses")
        # This UI's own button (CMS_UI_IDENTITY_PROVIDER, prompt 366): the same rule, but with no skip when the synth
        # knows no federated provider. The value ships in runtimeConfig.json either way, the SPA sends it as
        # `identity_provider`, and a provider the client doesn't permit makes the Hosted UI refuse the sign-in
        # (review p366 c1 W3).
        _ui_idp = self._ui_identity_provider
        if _ui_idp and not cms_ui_sign_in.provider_permitted(
                _ui_idp, extra_idps=os.environ.get("CLIENT_EXTRA_IDPS", ""), federate_created=_federate_creds_present):
            raise ValueError(
                f"{cms_ui_sign_in.IDP_ENV_KEY}={_ui_idp!r} is not a provider CMSUserPoolClient permits: "
                "add it to CLIENT_EXTRA_IDPS (it must already exist on the pool), or set the name the pool uses")
        self.cs_portal_client = cs_portal_client(
            self,
            user_pool=self.user_pool,
            portal_origin=(self.node.try_get_context("connectedServicesUiCallbackOrigin") or ""),
            federate_allowed=_portal_idp_permitted,
            federate_idp=getattr(self, "federate_idp", None) if _portal_idp == CS_PORTAL_DEFAULT_IDP else None,
            identity_provider=_portal_idp,
        )
        CfnOutput(
            self, "CsPortalClientId",
            value=(self.cs_portal_client or self.user_pool_client).user_pool_client_id,
            export_name=cs_portal_client_id_export(construct_id),
            description="App client the Connected Services portal signs in with; the OTA user routes accept only its ID tokens",
        )
        # What this stack's pinned Lambdas (main_api, FI, Command Center) accept: the override when set
        # (CS_PORTAL_COGNITO_CLIENT_ID; rollback or a client change on a running stage), else the portal's
        # client. The export above always names the real client.
        self.cs_portal_backend_client_id = (
            self._cs_portal_client_override
            or (self.cs_portal_client or self.user_pool_client).user_pool_client_id)

        # ── Platform contract keys (spec 2026-12-17-platform-core-modules, Design § 1) ───────────────────────
        # The UI stack is the interim platform-auth writer. cs-portal is the real client (the value the
        # CsPortalClientId output exports), never the override: the override is a backend pin for rollback.
        # Every group below is built unconditionally above, so each value is that group's Ref (its name).
        if not (construct_id.startswith("cms-") and construct_id.endswith("-ui")):
            raise ValueError(f"UI stack id {construct_id!r} is not cms-<stage>-ui; the platform keys need the stage")
        _platform_stage = construct_id[len("cms-"):-len("-ui")]
        _platform_contract = load_contract()
        _groups_by_name = {
            child.group_name: child.ref
            for child in self.node.children if isinstance(child, cognito.CfnUserPoolGroup)
        }
        _platform_values = {
            "contract-version": _platform_contract["contractVersion"],
            "auth/user-pool-id": self.user_pool.user_pool_id,
            "auth/user-pool-arn": self.user_pool.user_pool_arn,
            "auth/domain": (f"{cognito_domain_prefix}.auth.{self.region}.amazoncognito.com"
                            if cognito_domain_prefix else "none"),
            "auth/clients/fleet-console": self.user_pool_client.user_pool_client_id,
            "auth/clients/cs-portal": (self.cs_portal_client or self.user_pool_client).user_pool_client_id,
        }
        for _group in (
            "platform-admin", "fleet-operator", "fleet-viewer", "fleet-guest",
            "dealer-admin", "service-advisor", "f-and-i-manager", "district-manager", "parts-manager", "bdc-rep",
            "dms-viewer", "dms-technician", "vehicle-owner", "fleet-driver", "product-engineer",
            "connected-services", "subscriber", "dispatcher", "sw-release-manager", "ota-campaign-operator",
        ):
            _platform_values[f"groups/{_group}"] = _groups_by_name[_group]
        # The keys live in a nested stack: the UI stack sits at its resource budget (test_ui_stack_resource_budget),
        # and a nested stack counts as one resource. M2 moves the auth keys to platform-auth with the pool.
        self.platform_keys_stack = NestedStack(
            self, "PlatformKeys", description=f"Platform contract keys /platform/{_platform_stage}/* (interim writer: ui)")
        # Written after the WebSocket API exists (ws/url, interim until the platform API owns it in M3).
        self._platform_key_values = (_platform_stage, _platform_contract, _platform_values)
        # ui-analytics writes its keys in us-east-1; mirror them here when this Region differs (no cross-Region
        # reference: both sides build the names from _fleet_intelligence_naming). An environment-agnostic stack
        # (unresolved Region) is treated as us-east-1, as _stage_owner does.
        _platform_region, _ = _stage_owner.deploying_region_and_owner(Stack.of(self))
        if _platform_region != fi_naming.ADP_REGION:
            write_platform_keys(self.platform_keys_stack, _platform_stage, "ui", {
                "analytics/workgroup": fi_naming.workgroup_name(_platform_stage),
                "analytics/results-bucket": fi_naming.results_bucket_name(_platform_stage, self.account),
            }, contract=_platform_contract, mirror_of="ui-analytics")

        # Identity Pool
        self.identity_pool = cognito.CfnIdentityPool(
            self, "CMSIdentityPool",
            identity_pool_name=f"{construct_id}-identity",
            allow_unauthenticated_identities=self.node.try_get_context('cms.allow_unauth_map_auth') in (True, 'true', '1'),
            cognito_identity_providers=[
                cognito.CfnIdentityPool.CognitoIdentityProviderProperty(
                    client_id=self.user_pool_client.user_pool_client_id,
                    provider_name=self.user_pool.user_pool_provider_name
                )
            ]
        )
        
        # IAM role for unauthenticated users to access Location Services
        allow_unauth_map_auth = self.node.try_get_context('cms.allow_unauth_map_auth') in (True, 'true', '1')
        if allow_unauth_map_auth:
            unauthenticated_role = iam.Role(
                self, "CognitoUnauthenticatedRole",
                assumed_by=iam.FederatedPrincipal(
                    "cognito-identity.amazonaws.com",
                    {
                        "StringEquals": {
                            "cognito-identity.amazonaws.com:aud": self.identity_pool.ref
                        },
                        "ForAnyValue:StringLike": {
                            "cognito-identity.amazonaws.com:amr": "unauthenticated"
                        }
                    },
                    "sts:AssumeRoleWithWebIdentity"
                ),
                inline_policies={
                    "LocationServicesPolicy": iam.PolicyDocument(
                        statements=[
                            # New geo-maps actions for maps
                            iam.PolicyStatement(
                                effect=iam.Effect.ALLOW,
                                actions=[
                                    "geo-maps:GetTile",
                                    "geo-maps:GetStaticMap"
                                ],
                                resources=[
                                    f"arn:aws:geo-maps:{self.region}::provider/default",
                                    f"arn:aws:geo-maps:{self.region}::provider/default/*"
                                ]
                            ),
                            # Legacy geo actions for backward compatibility.
                            # Allow both the canonical UI-provisioned map
                            # (`cms-prod-ui-vehicle-map`, VectorEsriStreets)
                            # AND the legacy Here-source demo map
                            # (`cvs_location_map_test2`, VectorHereExplore).
                            # The CDK creates the canonical Esri map, but
                            # the demo's visual branding has historically
                            # used the Here vector style — operators flip
                            # the runtime config's `mapAuth.mapName` between
                            # the two depending on the look they want, so
                            # the IAM policy needs to permit either map for
                            # signed-out (pre-auth) tile loads.
                            #
                            # See `regenerate-runtime-config` Makefile
                            # target: it auto-prefers the Here map when
                            # present so the runtime config and IAM stay
                            # in sync without manual edits.
                            iam.PolicyStatement(
                                effect=iam.Effect.ALLOW,
                                actions=[
                                    "geo:GetMap*",
                                    "geo:DescribeMap"
                                ],
                                resources=[
                                    self.map.attr_arn,
                                    f"arn:aws:geo:{self.region}:{self.account}:map/cvs_location_map_test2",
                                ]
                            )
                        ]
                    )
                }
            )
        
        # IAM role for authenticated users to access Location Services
        authenticated_role = iam.Role(
            self, "CognitoAuthenticatedRole",
            assumed_by=iam.FederatedPrincipal(
                "cognito-identity.amazonaws.com",
                {
                    "StringEquals": {
                        "cognito-identity.amazonaws.com:aud": self.identity_pool.ref
                    },
                    "ForAnyValue:StringLike": {
                        "cognito-identity.amazonaws.com:amr": "authenticated"
                    }
                },
                "sts:AssumeRoleWithWebIdentity"
            ),
            inline_policies={
                "LocationServicesPolicy": iam.PolicyDocument(
                    statements=[
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=[
                                "geo:GetMap*",
                                "geo:DescribeMap",
                                "geo:SearchPlaceIndex*",
                                "geo:GetPlace",
                                "geo:CalculateRoute*"
                            ],
                            resources=[
                                f"arn:aws:geo:{self.region}:{self.account}:map/*",
                                f"arn:aws:geo:{self.region}:{self.account}:place-index/*",
                                f"arn:aws:geo:{self.region}:{self.account}:route-calculator/*"
                            ]
                        )
                    ]
                ),
                # Bedrock Agent invocation for the CMS UI's chat/assistant features.
                # Scoped to agent-aliases in this account/region only.
                "BedrockAgentInvokePolicy": iam.PolicyDocument(
                    statements=[
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=[
                                "bedrock:InvokeAgent",
                            ],
                            resources=[
                                f"arn:aws:bedrock:{self.region}:{self.account}:agent-alias/*",
                            ]
                        )
                    ]
                )
            }
        )
        
        # Attach roles to identity pool
        auth_roles: dict = {"authenticated": authenticated_role.role_arn}
        if allow_unauth_map_auth:
            auth_roles["unauthenticated"] = unauthenticated_role.role_arn
        cognito.CfnIdentityPoolRoleAttachment(
            self, "IdentityPoolRoleAttachment",
            identity_pool_id=self.identity_pool.ref,
            roles=auth_roles,
        )
        
        # Private S3 bucket (secure)
        # Bucket name is suffixed with -{account}-{region} per spec
        # `2026-06-03-cms-ui-frontend-bucket-region-suffix` — S3 bucket
        # names are GLOBAL; the (account, region) tuple prevents
        # cross-region collisions when the same construct is deployed
        # in more than one region (e.g. clean-deploy harness validation
        # in ap-northeast-1 against a live us-west-2 staging stack).
        # Mirrors the storage_stack.py + data_processing_stack.py pattern.
        self.frontend_bucket = s3.Bucket(
            self, "FrontendBucket",
            bucket_name=f"{construct_id}-frontend-{self.account}-{self.region}",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            public_read_access=False
        )
        
        # Origin Access Control for secure CloudFront access.
        # OAC names occupy CloudFront's PARTITION-GLOBAL namespace, so the name
        # MUST be a function of {stage, account, region} — not {stage} alone.
        # Hashing self.stack_id was region-BLIND: stack_id is an unresolved CDK
        # token at synth time whose string form is identical across regions, so
        # both us-west-2 and ap-northeast-1 computed the same OAC name and
        # collided (AlreadyExists). Mirror the FrontendBucket {account}-{region}
        # pattern. See issues/2026-06-16-cms-ui-oac-cross-region-name-collision/
        # and ~/.kiro/steering/cross-region-namespace.md (check #1).
        import hashlib
        stack_hash = hashlib.md5(
            f"{construct_id}-{self.account}-{self.region}".encode()
        ).hexdigest()[:8]
        oac = cloudfront.CfnOriginAccessControl(
            self, "FrontendOAC",
            origin_access_control_config=cloudfront.CfnOriginAccessControl.OriginAccessControlConfigProperty(
                name=f"{construct_id}-oac-{self.region}-{stack_hash}",
                origin_access_control_origin_type="s3",
                signing_behavior="always",
                signing_protocol="sigv4"
            )
        )

        # Optional custom domain for the CloudFront distribution.
        #
        # Opt in by setting BOTH:
        #   -c uiCustomDomain=cms.example.com
        #   -c uiCustomDomainCertArn=arn:aws:acm:us-east-1:<account>:certificate/<id>
        #
        # The cert MUST be in us-east-1 (CloudFront requirement) and must already
        # be ISSUED. The hosted zone for the domain must exist; if it lives in
        # the same AWS account we'll also upsert the A-record alias. If it
        # doesn't (e.g., delegated zones outside the account), set
        # -c uiCustomDomainManageDns=false and the stack will just attach
        # the cert+alias to CloudFront, leaving DNS to whatever manages it.
        #
        # CROSS-REGION GUARD (optional, recommended for any operator who
        # may deploy the same stage to a second region):
        #   -c uiCustomDomainRegion=us-west-2     # staging home region
        #   -c uiCustomDomainRegion=us-east-1     # prod    home region
        #
        # CloudFront aliases (CNAMEs) are partition-global — the same alias
        # cannot be attached to two distributions across regions, so a manual
        # cross-region deploy of `cms-staging-ui` that inherits the primary
        # region's `uiCustomDomain` from a stale `deployment/cdk.context.json`
        # collides with HTTP 409 (alias already in use). When
        # `uiCustomDomainRegion` is set AND it does NOT equal the stack's
        # region (`Stack.of(self).region`), this stack SKIPS attaching the
        # domain, certificate, Route53 A-record alias, and CustomDomainURL
        # output. The distribution falls back to the default
        # `*.cloudfront.net` URL. A clear stderr warning is emitted naming
        # both the configured home region and the active stack region so the
        # operator sees the intentional skip.
        #
        # When `uiCustomDomainRegion` is UNSET, behavior is exactly as today
        # (region-agnostic attach when the pair is set). This preserves the
        # us-west-2 staging + us-east-1 prod deploys byte-for-byte and is the
        # supported backward-compatible default.
        #
        # Without the pair-opt-in, the distribution behaves exactly as
        # before: CloudFront default cert, default <dist-id>.cloudfront.net
        # URL only.
        ui_custom_domain = (self.node.try_get_context("uiCustomDomain") or "").strip()
        ui_custom_domain_cert_arn = (
            self.node.try_get_context("uiCustomDomainCertArn") or ""
        ).strip()
        ui_custom_domain_manage_dns = str(
            self.node.try_get_context("uiCustomDomainManageDns") or "true"
        ).lower() not in ("false", "0", "no")
        ui_custom_domain_region = (
            self.node.try_get_context("uiCustomDomainRegion") or ""
        ).strip()

        # Pair-must-be-set validation (preserved — surfaces partial configs
        # before the region guard so the operator gets the more actionable
        # error first).
        if (ui_custom_domain or ui_custom_domain_cert_arn) and not (
            ui_custom_domain and ui_custom_domain_cert_arn
        ):
            raise ValueError(
                "uiCustomDomain and uiCustomDomainCertArn must both be set "
                "(or both unset). Got domain={!r} cert_arn={!r}".format(
                    ui_custom_domain, ui_custom_domain_cert_arn
                )
            )

        # Region guard: when uiCustomDomainRegion is set and does not match
        # this stack's region, intentionally SKIP attaching the partition-
        # global CNAME so we don't 409-collide with the home-region
        # distribution. Backward-compatible: empty region context = today's
        # behavior.
        ui_custom_domain_region_skip = bool(
            ui_custom_domain
            and ui_custom_domain_cert_arn
            and ui_custom_domain_region
            and ui_custom_domain_region != self.region
        )
        if ui_custom_domain_region_skip:
            print(
                f"  [ui_stack] uiCustomDomainRegion={ui_custom_domain_region!r} "
                f"!= Stack.region={self.region!r} for {construct_id}; "
                f"SKIPPING custom domain attachment "
                f"(domain={ui_custom_domain!r}). Distribution will use the "
                f"default *.cloudfront.net URL in this region. This is the "
                f"cross-region-namespace guard — set uiCustomDomainRegion to "
                f"the active region to attach the domain here.",
                file=sys.stderr,
            )

        # Single source of truth for the three downstream consumers
        # (CloudFront distribution_kwargs, Route53 ARecord, CustomDomainURL
        # CfnOutput). When False, the distribution + DNS + output all
        # collectively skip in a consistent way.
        ui_custom_domain_attached = (
            bool(ui_custom_domain)
            and bool(ui_custom_domain_cert_arn)
            and not ui_custom_domain_region_skip
        )
        # Exposed for the synth-time domain-alias guard (app.py ::
        # enforce_ui_domain_alias). Authoritative signal of whether the
        # custom-domain alias is attached in this synth — the guard fails fast
        # if a home-region staging deploy would drop it.
        self.ui_custom_domain_attached = ui_custom_domain_attached

        distribution_kwargs = {}

        # ── WAF attach (Phase B blocker #2) ──────────────────────────────────
        # CloudFront takes the WebACL *ARN* for WAFv2 (the `web_acl_id` prop name is
        # historical — it accepted a WAF Classic id). Supplied via context because the
        # WebACL lives in us-east-1 while this stack may be us-west-2, and CloudFormation
        # has no cross-region exports. Same idiom as uiCustomDomainCertArn above.
        # Absent context = no WAF attached, which is why Phase B's blocker gate checks
        # the LIVE distribution rather than trusting synth.
        _waf_web_acl_arn = (self.node.try_get_context("wafWebAclArn") or "").strip()
        if _waf_web_acl_arn:
            distribution_kwargs["web_acl_id"] = _waf_web_acl_arn
            print(f"  [ui_stack] WAF WebACL attached to {construct_id}")
        if ui_custom_domain_attached:
            cert = acm.Certificate.from_certificate_arn(
                self, "UiCustomDomainCert", ui_custom_domain_cert_arn
            )
            distribution_kwargs["domain_names"] = [ui_custom_domain]
            distribution_kwargs["certificate"] = cert

        # ── Edge auth gate — staging-only ────────────────────────────────────
        # Reference an externally-created CloudFront Key Group by ID. The Key
        # Group itself, the underlying RSA key pair, the KMS encryption key,
        # the Secrets Manager secret, and the external SSO gate's onboard
        # call are all configured out-of-band by the operator per the
        # internal staging-gate runbook. CDK ONLY references the existing
        # Key Group ID via cdk.context.json.
        #
        # Gating: construct_id == "cms-staging-ui" AND a non-empty
        # stagingGateKeyGroupId context. Prod (cms-prod-ui) and dev
        # (cms-dev-ui) never enter this branch — verified at synth time.
        staging_gate_key_group_id = (
            self.node.try_get_context("stagingGateKeyGroupId") or ""
        ).strip()
        is_staging_ui = construct_id == "cms-staging-ui"
        staging_gate_trusted_key_groups = []
        if is_staging_ui and staging_gate_key_group_id:
            staging_gate_key_group = cloudfront.KeyGroup.from_key_group_id(
                self, "StagingGateKeyGroup", staging_gate_key_group_id
            )
            staging_gate_trusted_key_groups = [staging_gate_key_group]
            print(
                f"  [ui_stack] staging edge auth gate ENABLED for "
                f"{construct_id} via Key Group ID {staging_gate_key_group_id}"
            )
        elif is_staging_ui and not staging_gate_key_group_id:
            print(
                "  [ui_stack] stagingGateKeyGroupId context not set; "
                "cms-staging-ui distribution will deploy WITHOUT the staging "
                "edge auth gate. Set -c stagingGateKeyGroupId=<id> in "
                "cdk.context.json once gate onboarding is complete (see the "
                "internal staging-gate runbook)."
            )

        # CloudFront distribution with OAC.
        #
        # The default cache behavior gets `trusted_key_groups` ONLY when the
        # staging edge auth gate is active (staging-only — see context-read
        # block above). The /js/cfs-handler.js path-pattern gets its own
        # additional behavior with NO trusted-key-group binding so the
        # handler script can load while the user is unauthenticated.
        #
        # Custom error responses:
        # - 404 → /index.html → 200  (preserved unchanged for SPA routing)
        # - 403 → /error/403.html → 403 when gate active (gate template)
        # - 403 → /index.html     → 200 when gate inactive (legacy SPA fallback
        #                                                  for missing keys)
        default_behavior_kwargs = dict(
            origin=origins.S3BucketOrigin(
                self.frontend_bucket,
                origin_access_control_id=oac.attr_id
            ),
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
        )
        if staging_gate_trusted_key_groups:
            default_behavior_kwargs["trusted_key_groups"] = staging_gate_trusted_key_groups

        staging_gate_additional_behaviors = None
        if staging_gate_trusted_key_groups:
            # CloudFront Function: rewrite SPA deep-link paths to /index.html so
            # S3+OAC serves a real object. Without this, paths like
            # /vehicles/management/VEH-xxx have no S3 key — S3 returns 403 (not
            # 404) under OAC, which re-triggers the auth gate even with valid
            # signed cookies.
            spa_rewrite_fn = cloudfront.Function(
                self, "SpaRewriteFunction",
                code=cloudfront.FunctionCode.from_inline("""
function handler(event) {
    var request = event.request;
    var uri = request.uri;
    // Rewrite paths with no file extension (SPA routes) to /index.html.
    // Exclude known static asset prefixes.
    if (!uri.includes('.') && uri !== '/') {
        request.uri = '/index.html';
    }
    return request;
}
"""),
                runtime=cloudfront.FunctionRuntime.JS_2_0,
            )

            # /js/cfs-handler.js MUST load BEFORE auth — explicit no-gate
            # path-pattern behavior so the handler script is fetchable
            # before any trusted-key-group check runs.
            staging_gate_additional_behaviors = {
                "/js/cfs-handler.js": cloudfront.BehaviorOptions(
                    origin=origins.S3BucketOrigin(
                        self.frontend_bucket,
                        origin_access_control_id=oac.attr_id
                    ),
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                    cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
                    # No trusted_key_groups — explicitly public.
                ),
            }
            default_behavior_kwargs["function_associations"] = [
                cloudfront.FunctionAssociation(
                    function=spa_rewrite_fn,
                    event_type=cloudfront.FunctionEventType.VIEWER_REQUEST,
                )
            ]

        staging_gate_error_responses = [
            cloudfront.ErrorResponse(
                http_status=404,
                response_http_status=200,
                response_page_path="/index.html"
            ),
        ]
        if staging_gate_trusted_key_groups:
            # Gate active: 403 must serve the gate template AND keep the
            # 403 status code (cfs-handler.js uses the response to drive its
            # redirect logic). ttl=0 prevents CloudFront from caching the 403
            # error response — without this, after signing succeeds and cookies
            # are set, the next request to the same path still gets the cached
            # 403 for up to 5 minutes (CloudFront's default error TTL).
            staging_gate_error_responses.append(cloudfront.ErrorResponse(
                http_status=403,
                response_http_status=403,
                response_page_path="/error/403.html",
                ttl=Duration.seconds(0)
            ))
        else:
            # Gate inactive: preserve the existing SPA fallback for missing
            # S3 keys (matches prod behavior).
            staging_gate_error_responses.append(cloudfront.ErrorResponse(
                http_status=403,
                response_http_status=200,
                response_page_path="/index.html"
            ))

        self.distribution = cloudfront.Distribution(
            self, "FrontendDistribution",
            default_behavior=cloudfront.BehaviorOptions(**default_behavior_kwargs),
            additional_behaviors=staging_gate_additional_behaviors,
            default_root_object="index.html",
            error_responses=staging_gate_error_responses,
            **distribution_kwargs
        )

        # Upsert the A-record alias when the hosted zone is in this account
        # AND the operator opted in to DNS management. The lookup is best-
        # effort — if the zone isn't here, we skip silently and trust the
        # operator to manage DNS externally (this is the common path for
        # delegated zones managed outside this account).
        #
        # Gated on `ui_custom_domain_attached` (NOT just the raw pair) so
        # the cross-region guard above flows through to DNS — we don't
        # write an A-record alias to a distribution that didn't get the
        # custom domain attached.
        if ui_custom_domain_attached and ui_custom_domain_manage_dns:
            # Infer the zone name by stripping the leading subdomain (e.g.
            # "cms.example.com" → zone "example.com").
            # Fall back to the full domain if there's no subdomain.
            zone_name = ".".join(ui_custom_domain.split(".")[1:]) or ui_custom_domain
            try:
                r53 = boto3.client('route53', region_name=self.region)
                zones = r53.list_hosted_zones_by_name(DNSName=zone_name, MaxItems="5")
                matching = [
                    z for z in zones.get('HostedZones', [])
                    if z['Name'].rstrip('.') == zone_name and not z.get('Config', {}).get('PrivateZone')
                ]
                # Also accept a zone named after the full custom domain (e.g.
                # Supernova delegations create a zone for the full subdomain).
                if not matching:
                    zones = r53.list_hosted_zones_by_name(DNSName=ui_custom_domain, MaxItems="5")
                    matching = [
                        z for z in zones.get('HostedZones', [])
                        if z['Name'].rstrip('.') == ui_custom_domain and not z.get('Config', {}).get('PrivateZone')
                    ]
                    if matching:
                        zone_name = ui_custom_domain
                if matching:
                    zone = route53.HostedZone.from_hosted_zone_attributes(
                        self, "UiCustomDomainZone",
                        hosted_zone_id=matching[0]['Id'].split('/')[-1],
                        zone_name=zone_name,
                    )
                    # When zone_name == ui_custom_domain the record_name is the
                    # apex (empty string); otherwise it's the subdomain label.
                    record_name = None if zone_name == ui_custom_domain else ui_custom_domain
                    route53.ARecord(
                        self, "UiCustomDomainAlias",
                        zone=zone,
                        record_name=record_name,
                        target=route53.RecordTarget.from_alias(
                            route53_targets.CloudFrontTarget(self.distribution)
                        ),
                    )
            except Exception as e:
                # Don't fail the synth if the DNS lookup hits permissions or
                # network issues — the cert+alias on CloudFront is still correct.
                print(f"  [ui_stack] Route53 zone lookup for '{zone_name}' "
                      f"failed; skipping A-record: {e}")
        
        # Bucket policy to allow CloudFront OAC access
        bucket_policy = iam.PolicyDocument(
            statements=[
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    principals=[iam.ServicePrincipal("cloudfront.amazonaws.com")],
                    actions=["s3:GetObject"],
                    resources=[f"{self.frontend_bucket.bucket_arn}/*"],
                    conditions={
                        "StringEquals": {
                            "AWS:SourceArn": f"arn:aws:cloudfront::{self.account}:distribution/{self.distribution.distribution_id}"
                        }
                    }
                )
            ]
        )
        
        s3.CfnBucketPolicy(
            self, "FrontendBucketPolicy",
            bucket=self.frontend_bucket.bucket_name,
            policy_document=bucket_policy
        )
        
        # main_api's DynamoDB tables (issue 2026-10-05-main-api-table-grant). The role
        # held Get/Put/Update/Delete/Query/Scan on `table/*`: every table in the account
        # and Region, including the AVX (vsa-*) and DMS (dms-*) tables. Now: the CMS
        # tables main_api's code names, each with its own indexes, and AVX's four tables
        # read-only on the three indexes main_api queries. Names follow the expressions
        # the Lambda's environment below uses. The guard,
        # tests/test_main_api_table_grant.py, derives the set from main_api's source and
        # the synthesized environment and fails on any table missing from, or extra in,
        # this grant: a new `.Table(...)` needs its table here.
        _main_api_stage = construct_id.replace("-ui", "").split("-", 1)[-1]
        _main_api_tables = sorted({
            table_names['fleets'], table_names['vehicles'], table_names['trips'],
            table_names['telemetry'], table_names['safety_events'],
            # safety_alerts_scoped.latest_table_name(): `<safety-events table>-latest`.
            f"{table_names['safety_events']}-latest",
            table_names['maintenance_events'], table_names['dashboard_metrics_cache'],
            # maintenance_alerts_read.summary_table_name(): `<alerts table>-latest`
            # (issues/2026-10-05-maintenance-alerts-fleet-scale).
            f"{table_names['maintenance_events']}-latest",
            table_names['vehicle_certificates'], table_names['drivers'],
            table_names['service_history'], table_names['fleet_enrollment'],
            table_names['dtc_history'], table_names['campaigns'],
            vehicle_link_codes_table_name,
            f"{storage_prefix}-subscriptions",
            # COMMANDS_TABLE is not set on the Lambda; the handler's default names it.
            f"{storage_prefix}-commands",
            # Named in the handler, not passed as env (warranty).
            f"{storage_prefix}-charging-sessions",
            f"cms-{_main_api_stage}-signal-catalog",
            f"cms-{_main_api_stage}-model-manifest",
            # cms-{stage}-event-catalog is read-only: MainApiEventCatalogRead below.
            # Same name as _cs_feed_cache_table_name below (CS_FEED_CACHE_TABLE_NAME).
            f"cms-{_main_api_stage}-storage-cs-feed-cache-{self.region}-{self.account}",
        })
        _main_api_table_arns = [
            arn
            for _t in _main_api_tables
            for arn in (
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{_t}",
                # An index holds only its own table's items, which this role already
                # reads in full; named per table, never `table/*/index/*`.
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{_t}/index/*",
            )
        ]
        # AVX's tables (vehicle findings route, FI Action Queue): read-only, and only
        # the indexes main_api queries (avx_findings.INDEX_NAME, fi_action_queue's
        # FINDINGS_BY_FLEET_INDEX and ACTIONS_BY_FLEET_INDEX). Decisions go through
        # AVX's own API (AVX_API_ENDPOINT), never a table write.
        _avx_prefix = f"arn:aws:dynamodb:{self.region}:{self.account}:table/vsa-{_main_api_stage}-avx"
        _main_api_avx_arns = [
            f"{_avx_prefix}-findings", f"{_avx_prefix}-actions",
            f"{_avx_prefix}-agent-runs", f"{_avx_prefix}-approval-rules",
            f"{_avx_prefix}-findings/index/by_vin",
            f"{_avx_prefix}-findings/index/by_fleet",
            f"{_avx_prefix}-actions/index/by_fleet",
        ]
        # A customer-managed policy, not a statement in the inline AppAccess: the table
        # list is ~5,000 characters, and IAM caps a role's inline policies at 10,240 in
        # total (review cycle 2, C1: AppAccess + the CDK default policy + the
        # hand-attached CmsDeviceFarmViewer would have reached ~10,320 and failed the
        # deploy). A managed policy has its own 6,144 limit, guarded by
        # tests/test_main_api_table_grant.py. The role references it, so CloudFormation
        # creates it before the role update that removes `table/*`.
        main_api_table_policy = iam.ManagedPolicy(
            self, "MainApiTablePolicy",
            description="main_api DynamoDB tables (issue 2026-10-05-main-api-table-grant)",
            statements=[
                iam.PolicyStatement(
                    sid="MainApiTables",
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
                        "dynamodb:DeleteItem", "dynamodb:Query", "dynamodb:Scan"
                    ],
                    resources=_main_api_table_arns,
                ),
                iam.PolicyStatement(
                    sid="MainApiAvxTablesRead",
                    effect=iam.Effect.ALLOW,
                    actions=["dynamodb:GetItem", "dynamodb:Query"],
                    resources=_main_api_avx_arns,
                ),
                # Vehicle trip lists fetch the page's driver names in one BatchGetItem
                # (index.py, vehicle-trips); without it every name failed and showed as
                # a raw id (issue 2026-10-05-trip-driver-names-batchget-denied). Drivers
                # table only: the other batch call (driver trips, vehicles table) falls
                # back to GetItem by design.
                iam.PolicyStatement(
                    sid="MainApiDriversBatchGet",
                    effect=iam.Effect.ALLOW,
                    actions=["dynamodb:BatchGetItem"],
                    resources=[f"arn:aws:dynamodb:{self.region}:{self.account}:table/{table_names['drivers']}"],
                ),
                # The event catalog decides which readings raise alerts and how severe they
                # are; main_api only reads it, by Scan (/api/v1/event-catalog, dtc_text.py),
                # and only the seed scripts write it. The table has no index.
                # issues/2026-12-08-catalog-write-and-flink-role-grants/
                iam.PolicyStatement(
                    sid="MainApiEventCatalogRead",
                    effect=iam.Effect.ALLOW,
                    actions=["dynamodb:Scan"],
                    resources=[f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{_main_api_stage}-event-catalog"],
                ),
                # T3.4: campaign status — main_api reads by vehicleId and campaignId-index
                # only (D6: Flink processor is the sole writer). Separate from MainApiTables
                # to avoid granting PutItem/UpdateItem/DeleteItem/Scan. W10 fix.
                iam.PolicyStatement(
                    sid="VehicleCampaignStatusQuery",
                    effect=iam.Effect.ALLOW,
                    actions=["dynamodb:Query"],
                    resources=[
                        f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{_main_api_stage}-vehicle-campaign-status",
                        f"arn:aws:dynamodb:{self.region}:{self.account}:table/cms-{_main_api_stage}-vehicle-campaign-status/index/campaignId-index",
                    ],
                ),
            ],
        )

        # Lambda execution role with minimal permissions
        lambda_role = iam.Role(
            self, "LambdaExecutionRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AWSLambdaBasicExecutionRole"),
                iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AWSLambdaVPCAccessExecutionRole"),
                main_api_table_policy,
            ],
            inline_policies={
                "AppAccess": iam.PolicyDocument(
                    statements=[
                        # DynamoDB tables: MainApiTablePolicy (managed) above.
                        # D-G5e (spec 2026-09-02-cms-dms-service-convergence T5.2):
                        # VIN→vehicleId resolution for GET/POST /api/v1/service-history.
                        # vehicleId != vin on some vehicles (divergent on 3/8 sampled;
                        # issues/2026-09-05-vehicleid-diverges-from-vin/). Step 2 of the
                        # two-step resolver queries vin-index on the vehicles table when
                        # GetItem misses. A GSI query is authorised against the index ARN,
                        # not the table ARN. (The role's old `table/*` grant did match index
                        # ARNs, since `*` spans `/`; IAM simulation and the deployed live run
                        # showed index lookups passing under it, per AVX spec
                        # 2026-10-02-fi-action-queue-stage-a decisions.md, 2026-10-04 Group 6
                        # entry. Issue 2026-10-05-main-api-table-grant replaced it
                        # with `MainApiTablePolicy`, which names each table and its
                        # `index/*`; this literal statement was kept unchanged there.)
                        # Scoped to a SINGLE literal ARN; NOT `index/*` — no scan fallback
                        # by design (storage_stack.py:498 records that a scan fallback
                        # "made a MISSING index look merely like a slow one for months").
                        # Pinned by deployment/stacks/test_main_api_vin_index_grant.py:
                        # asserts the literal ARN is present AND that no resource ends in
                        # `/index/*` (so a widening edit fails immediately).
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=["dynamodb:Query"],
                            resources=[
                                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{storage_prefix}-vehicles/index/vin-index",
                            ]
                        ),
                        # Provisioning. CreateThing, CreateKeysAndCertificate and
                        # AttachThingPrincipal are unchanged from the original grant.
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=[
                                "iot:CreateThing", "iot:CreateKeysAndCertificate",
                                "iot:AttachThingPrincipal"
                            ],
                            resources=["*"]
                        ),
                        # T3.3 (spec 2026-10-01-cms-iot-device-policy-vin-binding,
                        # security review Group 2 S3): narrowed from "*".
                        # CreatePolicy: only the two CMS device policies (scoped, and
                        # the sim one for the {vin}-sim* client IDs; issue
                        # 2026-12-17-device-policy-sim-client-ids-any-cert), so this
                        # role cannot create a new broad policy.
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=["iot:CreatePolicy"],
                            resources=[
                                f"arn:aws:iot:{self.region}:{self.account}:policy/CMS-Vehicle-IoT-Policy-Scoped",
                                f"arn:aws:iot:{self.region}:{self.account}:policy/CMS-Vehicle-IoT-Policy-Sim",
                            ]
                        ),
                        # AttachPrincipalPolicy: the IoT service reference lists the
                        # certificate as this action's only resource and no condition
                        # keys, so IAM cannot limit WHICH policy is attached. Narrowed to
                        # certificates in this account and Region; the policy itself is
                        # limited by which IoT policies exist (see the spec's T3.3 plan).
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=["iot:AttachPrincipalPolicy"],
                            resources=[f"arn:aws:iot:{self.region}:{self.account}:cert/*"]
                        ),
                        # T2.1b (spec 2026-10-01-cms-iot-device-policy-vin-binding):
                        # New provisioning calls required by _issue_vehicle_certificate.
                        #
                        # ListThings has no resource-level permissions in AWS IoT — the
                        # resource must be "*". Used to check vehicleId uniqueness before
                        # minting a certificate and again after setting the attribute.
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=["iot:ListThings"],
                            resources=["*"]
                        ),
                        # UpdateThing: set the vehicleId attribute on the thing.
                        # Scoped to things in this account and region only.
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=["iot:UpdateThing"],
                            resources=[f"arn:aws:iot:{self.region}:{self.account}:thing/*"]
                        ),
                        # SDV OTA v1a D4: provisioning types each thing by its model
                        # (iot_device_policy.ensure_thing_type creates the model's thing type
                        # or describes the existing one). Thing types only, in this account
                        # and Region; issue 2026-12-12-main-api-thing-type-grant-missing.
                        # Pinned by tests/test_main_api_thing_type_grant.py.
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=["iot:CreateThingType", "iot:DescribeThingType"],
                            resources=[f"arn:aws:iot:{self.region}:{self.account}:thingtype/*"]
                        ),
                        # Vehicle DELETE removes the vehicle's IoT credentials
                        # (issues/2026-10-05-vehicle-delete-leaves-iot-keys,
                        # main_api/vehicle_iot_teardown.py): detach, deactivate and
                        # delete its certificates, delete its thing. Resource types
                        # per the Service Authorization Reference (AWS IoT); none of
                        # these has a condition key, so IAM cannot limit
                        # UpdateCertificate to newStatus=INACTIVE. The code only ever
                        # passes INACTIVE (pinned by test_vehicle_delete_iot_teardown.py).
                        # This reverses the 2026-10-04 "W5" removal of
                        # UpdateCertificate/DeleteCertificate for a new need; the
                        # issue's report.md records why the risk is acceptable (this
                        # role can already mint a working certificate for any vehicle).
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=[
                                "iot:UpdateCertificate", "iot:DeleteCertificate",
                                "iot:DetachPolicy", "iot:DetachThingPrincipal",
                                "iot:ListPrincipalThings",
                            ],
                            resources=[f"arn:aws:iot:{self.region}:{self.account}:cert/*"]
                        ),
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=["iot:DescribeThing", "iot:ListThingPrincipals", "iot:DeleteThing"],
                            resources=[f"arn:aws:iot:{self.region}:{self.account}:thing/*"]
                        ),
                        # ListAttachedPolicies has no resource type, so "*".
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=["iot:ListAttachedPolicies"],
                            resources=["*"]
                        ),
                        # Policy version management for CMS-Vehicle-IoT-Policy-Scoped and
                        # CMS-Vehicle-IoT-Policy-Sim only.
                        # GetPolicy: read the current default version for drift detection.
                        # ListPolicyVersions / CreatePolicyVersion / DeletePolicyVersion:
                        # republish-on-drift logic that keeps the deployed document in sync
                        # with iot_device_policy.render_device_policy() / render_sim_policy().
                        # Scoped to the exact named policies; NOT policy/* so that this role
                        # cannot touch unrelated IoT policies in the account.
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=[
                                "iot:GetPolicy", "iot:ListPolicyVersions",
                                "iot:CreatePolicyVersion", "iot:DeletePolicyVersion"
                            ],
                            resources=[
                                f"arn:aws:iot:{self.region}:{self.account}:policy/CMS-Vehicle-IoT-Policy-Scoped",
                                f"arn:aws:iot:{self.region}:{self.account}:policy/CMS-Vehicle-IoT-Policy-Sim",
                            ]
                        ),
                        # Spec 2026-10-03-cms-iot-key-delivery § D1, § IAM:
                        # main_api Lambda writes vehicle certificate material into
                        # Secrets Manager (never reads it).  GetSecretValue is
                        # intentionally absent — the task role covers workers that
                        # need to read.  No wildcard action or wildcard resource.
                        # W2 (review g2-cycle1): stage derived from construct_id,
                        # not from the deploying shell, for the same reason
                        # DEPLOYMENT_STAGE below uses construct_id (line 2672).
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=[
                                "secretsmanager:CreateSecret",
                                "secretsmanager:PutSecretValue",
                                "secretsmanager:DescribeSecret",
                                "secretsmanager:TagResource",
                            ],
                            resources=[
                                f"arn:aws:secretsmanager:{self.region}:{self.account}:secret:"
                                f"cms/{construct_id.replace('-ui', '').split('-', 1)[-1]}/vehicle-cert/*"
                            ]
                        ),
                        # Vehicle DELETE force-deletes the vehicle's key secret
                        # (issues/2026-10-05-vehicle-delete-leaves-iot-keys).
                        # Same prefix as the writer statement above; its own
                        # statement so the writer's exact action set stays pinned.
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=["secretsmanager:DeleteSecret"],
                            resources=[
                                f"arn:aws:secretsmanager:{self.region}:{self.account}:secret:"
                                f"cms/{construct_id.replace('-ui', '').split('-', 1)[-1]}/vehicle-cert/*"
                            ]
                        ),
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=[
                                "cognito-idp:ListUsers", "cognito-idp:AdminCreateUser",
                                "cognito-idp:AdminDeleteUser", "cognito-idp:AdminUpdateUserAttributes",
                                "cognito-idp:AdminAddUserToGroup", "cognito-idp:AdminRemoveUserFromGroup",
                                "cognito-idp:AdminListGroupsForUser", "cognito-idp:AdminDisableUser",
                                "cognito-idp:AdminEnableUser", "cognito-idp:AdminResetUserPassword",
                                "cognito-idp:AdminSetUserPassword",
                            ],
                            resources=[self.user_pool.user_pool_arn]
                        ),
                        # Read + lock/unlock the driver-facing (VSA) pool from
                        # the CMS operator UI. Scoped down to Get + enable/disable
                        # + attribute update only — no create/delete here (the
                        # seed script owns provisioning via admin_create_user
                        # in the seed-side boto3 session).
                        #
                        # AdminUpdateUserAttributes is required for /api/v1/driver-users/*
                        # PATCH routes (e.g., editing a driver's name/phone from
                        # the operator UI) — ported from a previous inline hotfix
                        # on the live role that wasn't in CDK.
                        iam.PolicyStatement(
                            effect=iam.Effect.ALLOW,
                            actions=[
                                "cognito-idp:AdminGetUser",
                                "cognito-idp:AdminEnableUser",
                                "cognito-idp:AdminDisableUser",
                                "cognito-idp:AdminUpdateUserAttributes",
                            ],
                            resources=[
                                # Part A 2026-06-16: scope to the resolved driver pool
                                # (defaults to the in-stack CMS pool) — removes the prior
                                # `userpool/*` wildcard that granted Admin* over every pool
                                # in the account when vsaUserPoolId was unset.
                                f"arn:aws:cognito-idp:{self.region}:{self.account}:userpool/"
                                + (self.node.try_get_context('vsaUserPoolId') or self.user_pool.user_pool_id)
                            ]
                        ),
                        # (Retired 2026-09-06 per spec `2026-09-05-cms-vfo-teardown`)
                        # The VFO knowledge-base S3 bucket was deleted. Grants
                        # for `s3:ListBucket` + `s3:GetObject` on
                        # `cms-{stage}-vfo-knowledge-base-{region}-{account}`
                        # removed here.
                    ]
                )
            }
        )
        
        # API Lambda functions
        self.api_functions = {}
        
        # Fleet management API
        # Extra Cognito pools (e.g. a SEPARATE driver-facing pool) trusted by the
        # CMS UI API in addition to the CMS operator pool. Reads the same env var
        # the data-processing stack consumes (CMS_EXTRA_USER_POOL_IDS). Needed only
        # for a multi-pool topology; in the consolidated single-pool deployment
        # (staging) the iOS app and Fleet UI already share self.user_pool, so this
        # is left empty. The driver-vs-operator distinction is enforced by the
        # main_api claim-based guard (DRIVER_SELF_GUARD_ENABLED), NOT by pool id.
        cms_extra_pool_ids = [
            p.strip() for p in os.environ.get('CMS_EXTRA_USER_POOL_IDS', '').split(',')
            if p.strip()
        ]

        # ── Connected Services consumer wiring (spec
        # 2026-09-10-cms-connected-services-consumer, T2.3a) ──────────────────
        #
        # Three values the main_api Connected Services proxy routes need. All
        # three are runtime-only failures if wrong — the stack reports
        # UPDATE_COMPLETE either way — so they are pinned by
        # stacks/tests/test_ui_stack_connected_services_consumer.py, which
        # DERIVES the two key names from connected_services_proxy.ENV_* rather
        # than restating them.
        _cs_stage = construct_id.replace("-ui", "").split("-", 1)[-1]

        # (1) The producer's API endpoint, imported from the CFN export
        # `subscriptions_stack.py` already publishes, so it cannot drift from
        # the deployed URL.
        #
        # THE IMPORT IS GATED, DELIBERATELY. `cms-{stage}-ui` deploys on every
        # stage; `cms-{stage}-subscriptions` is opt-in behind
        # DEPLOY_SUBSCRIPTIONS (app.py:323). An ungated Fn.import_value would
        # therefore make THIS stack un-deployable everywhere the producer is
        # absent — including prod today and every clean-deploy run — with "No
        # export named cms-{stage}-subscriptions-api-endpoint found", and would
        # additionally pin the producer's output forever, because CloudFormation
        # refuses to delete or change an export another stack imports. Bricking
        # the highest-blast-radius stack in the repo to save one env var is not
        # a trade worth making, so the import is gated on the same signal that
        # decides whether the export exists at all.
        #
        # Empty is a SUPPORTED configuration, not a deploy failure: the route
        # fails closed at runtime with an explanatory 502 `config_missing`.
        # Same posture, and same reasoning, as DMS_API_ENDPOINT below.
        #
        # Context override first, for a producer this stack cannot import (a
        # different account or region has no importable export). Note the guard
        # is on DEPLOY_SUBSCRIPTIONS — a real string — and never on the
        # truthiness of the import itself: a CFN token is ALWAYS truthy and
        # never empty, which is the trap CVX's vsa-core-stack.ts hit in three
        # places (`if (arnProp)` granting unconditionally).
        _cs_producer_endpoint_ctx = (
            self.node.try_get_context('csProducerApiEndpoint') or ''
        ).strip()
        if _cs_producer_endpoint_ctx:
            _cs_producer_endpoint = _cs_producer_endpoint_ctx
        elif os.environ.get('DEPLOY_SUBSCRIPTIONS') == 'true':
            _cs_producer_endpoint = Fn.import_value(
                f"cms-{_cs_stage}-subscriptions-api-endpoint"
            )
        else:
            _cs_producer_endpoint = ''

        # (2) CMS's own subscription_id. Not a credential (the password in the
        # same secret is), so it does not warrant a per-invocation secret read.
        # Per-environment value — never a literal here, per the publish surface.
        _cs_subscription_id = (
            self.node.try_get_context('csSubscriptionId')
            or os.environ.get('CS_SUBSCRIPTION_ID', '')
        ).strip()

        # (3) The subscriber credential's secret name. Passed explicitly because
        # the handler CANNOT derive it: the name embeds the account id, which a
        # Lambda cannot know without an STS call. Building it once here also
        # means the IAM grant below and the reader consume the same expression,
        # so they cannot drift — the property test_dms_api_endpoint_env.py
        # exists to protect. Matches scripts/provision-cms-subscriber.py:193.
        _cs_subscriber_secret_name = (
            f"cms-{_cs_stage}-connected-services-subscriber-"
            f"{self.region}-{self.account}"
        )

        # (4) Feed-cache table (T2.6). DERIVED, like the secret name above and for
        # the same reason: a Lambda cannot know the account without an STS call,
        # and threading it as context would create a second source of truth for a
        # name that must match `connected_services_consumer_stack.py:166` exactly.
        # A mismatch is not a synth error — it is a GetItem against a table that
        # does not exist, which `DynamoFeedCache` swallows by design, so the only
        # symptom would be a cache that never hits and a feed that is merely
        # slow. `test_feed_cache_table_name_matches_the_consumer_stack` compares
        # the two expressions so drift fails at test time instead.
        #
        # Empty is NOT used here: unlike the producer endpoint, this name is
        # always computable. Whether the TABLE exists is a separate question, and
        # the answer is "not until `cms-{stage}-connected-services-consumer` is
        # deployed" — which the cache handles as a permanent miss rather than an
        # error, so pointing at a not-yet-created table is safe and self-healing.
        _cs_feed_cache_table_name = (
            f"cms-{_cs_stage}-storage-cs-feed-cache-"
            f"{self.region}-{self.account}"
        )

        # Freshness window. The CS producer's own feed refresh cadence is not
        # published to CMS, so this window is a judgment call: long enough to
        # avoid spending a producer round trip per page view for data that
        # cannot have changed, short enough that a demo doesn't show visibly
        # stale numbers. Overridable per stage via env for a demo that wants
        # to see every write land immediately (`0` disables the cache
        # entirely); the handler falls back to its own documented default
        # when this is absent or unparseable, so it can never be the reason the
        # feed stops working.
        _cs_feed_cache_ttl_seconds = os.environ.get(
            'CS_FEED_CACHE_TTL_SECONDS', '60'
        ).strip() or '60'

        # ── Device Farm iOS viewer (spec 2026-09-29-device-farm-viewer) ──────
        # Six env vars + one IAM policy previously lived only on the deployed
        # Lambda / role (set by hand on staging). The next `cdk deploy cms-{stage}-ui`
        # replaced Environment.Variables wholesale, dropping all six, and every
        # /api/v1/device-farm/* route answered 503 "Device Farm not enabled" until
        # the values were re-patched. Same drift class as CS_PRODUCER_API_ENDPOINT
        # and DRIVER_SELF_GUARD_ENABLED — an unthreaded delivery path is a silent
        # feature toggle. See issues/2026-09-29-device-farm-viewer-config-not-in-cdk/.
        #
        # Absent-means-off, deliberately: DEVICE_FARM_ENABLED defaults to '' and
        # the handler checks `in ('1', 'true', 'yes')` before touching any Device
        # Farm API, so a stage that does not thread the values keeps returning
        # the current 503 and a fresh external deploy still succeeds. No stage
        # currently opts in outside staging.
        _device_farm_enabled = (
            self.node.try_get_context('deviceFarmEnabled')
            or os.environ.get('DEVICE_FARM_ENABLED', '')
        ).strip()
        _device_farm_project_arn = (
            self.node.try_get_context('deviceFarmProjectArn')
            or os.environ.get('DEVICE_FARM_PROJECT_ARN', '')
        ).strip()
        _device_farm_device_arn = (
            self.node.try_get_context('deviceFarmDeviceArn')
            or os.environ.get('DEVICE_FARM_DEVICE_ARN', '')
        ).strip()
        _device_farm_ipa_bucket = (
            self.node.try_get_context('deviceFarmIpaBucket')
            or os.environ.get('DEVICE_FARM_IPA_S3_BUCKET', '')
        ).strip()
        _device_farm_ipa_key = (
            self.node.try_get_context('deviceFarmIpaKey')
            or os.environ.get('DEVICE_FARM_IPA_S3_KEY', 'ios/MeridianMotorsCompanion.ipa')
        ).strip() or 'ios/MeridianMotorsCompanion.ipa'
        # The upload ARN changes on every iOS app rebuild (a new `CreateUpload`
        # produces a new opaque id), which is a real irritation for the operator.
        # A follow-on can move this to a runtime SSM lookup so a rebuild does
        # not need a stack redeploy; scoped-out here to match the other five
        # and keep the drift-fix minimal.
        _device_farm_ipa_upload_arn = (
            self.node.try_get_context('deviceFarmIpaUploadArn')
            or os.environ.get('DEVICE_FARM_IPA_UPLOAD_ARN', '')
        ).strip()

        # Stage suffix used for the IAM defaults below. Derived from
        # construct_id (not the shell env) for the same reason
        # DEPLOYMENT_STAGE below is: a deploy path that forgets to export it
        # must not be able to change which stage's resources are granted.
        _device_farm_stage = construct_id.replace('-ui', '').split('-', 1)[-1]

        # Extract the project id (UUID after `project:`) for the DeviceFarmSession
        # resource list. Default to a sentinel so a stage without a project ARN
        # still produces a syntactically valid IAM statement that grants nothing.
        # A Device Farm project ARN is
        # `arn:aws:devicefarm:<region>:<account>:project:<uuid>`, so the id is the
        # trailing segment after the last colon.
        if ':project:' in _device_farm_project_arn:
            _device_farm_project_id = _device_farm_project_arn.rsplit(':', 1)[-1]
        else:
            _device_farm_project_id = 'unconfigured'

        # IPA bucket for the IAM grant defaults to the stage-scoped placeholder
        # so unconfigured stages get an inert grant on a bucket that does not
        # exist. Do NOT accept an arbitrary externally-supplied bucket name here
        # without stage/account scoping — that would be a real widening.
        _device_farm_bucket_for_iam = (
            _device_farm_ipa_bucket
            or f"cms-{_device_farm_stage}-device-farm-ipa-{self.account}"
        )

        # Four PolicyStatements — reproducing the CmsDeviceFarmViewer inline
        # policy set by hand on the live staging Lambda role, so a fresh stack
        # can be built from CDK alone. Scope preserved as-is-today (see the
        # scope-mutation guards in stacks/tests/test_ui_stack_device_farm_iam.py):
        #   * DeviceFarmSession grants the seven session/upload actions on THIS
        #     project ARN + its children, plus wildcards for the runtime resource
        #     types (device / upload / session / remoteaccesssession) the service
        #     hands out per session — those are session-scoped, not tenant-scoped,
        #     but Device Farm ARNs are UUIDs and cannot be pre-declared here.
        #   * DeviceFarmRemoteDriverEndpoint is the exotic `project:session`
        #     literal Device Farm authorises `GetRemoteAccessSession` against
        #     when returning the WebDriver endpoint URL — not a typo, per the
        #     issue report's Investigation.
        #   * IpaBucketRead is `s3:GetObject` on the ONE prefix the viewer reads
        #     (ios/*) on the stage-scoped IPA bucket. Not `s3:*` on the bucket,
        #     not `s3:GetObject` on `*`.
        #   * DemoPasswordRead uses the `-??????` suffix wildcard rather than
        #     the literal 6-char suffix currently on the live policy. Same
        #     posture as `_cs_secret_read_statement` above and for the same
        #     reason: Secrets Manager appends a random suffix at CREATION so
        #     rotation would break a literal-suffix grant. Still one-secret-
        #     scoped by basename — a prefix wildcard like `secret:cms-*` would
        #     read every CMS secret on the stage and is asserted against below.
        _device_farm_policy_statements = [
            iam.PolicyStatement(
                sid="DeviceFarmSession",
                effect=iam.Effect.ALLOW,
                actions=[
                    "devicefarm:CreateRemoteAccessSession",
                    "devicefarm:GetRemoteAccessSession",
                    "devicefarm:StopRemoteAccessSession",
                    "devicefarm:CreateUpload",
                    "devicefarm:GetUpload",
                    "devicefarm:InstallToRemoteAccessSession",
                    "devicefarm:ListDevices",
                ],
                resources=[
                    f"arn:aws:devicefarm:{self.region}:{self.account}"
                    f":project:{_device_farm_project_id}",
                    f"arn:aws:devicefarm:{self.region}:{self.account}"
                    f":project:{_device_farm_project_id}/*",
                    # Device Farm devices are a partition-shared resource type;
                    # the account segment is intentionally empty in the ARN.
                    f"arn:aws:devicefarm:{self.region}::device:*",
                    f"arn:aws:devicefarm:{self.region}:{self.account}:upload:*",
                    f"arn:aws:devicefarm:{self.region}:{self.account}:session:*",
                    f"arn:aws:devicefarm:{self.region}:{self.account}"
                    ":remoteaccesssession:*",
                ],
            ),
            iam.PolicyStatement(
                sid="DeviceFarmRemoteDriverEndpoint",
                effect=iam.Effect.ALLOW,
                actions=["devicefarm:GetRemoteAccessSession"],
                # Literal `project:session` scope — Device Farm authorises the
                # remoteDriverEndpoint read on this exact ARN shape. See the
                # report's Investigation.
                resources=[
                    f"arn:aws:devicefarm:{self.region}:{self.account}:project:session"
                ],
            ),
            iam.PolicyStatement(
                sid="IpaBucketRead",
                effect=iam.Effect.ALLOW,
                actions=["s3:GetObject"],
                resources=[f"arn:aws:s3:::{_device_farm_bucket_for_iam}/ios/*"],
            ),
            iam.PolicyStatement(
                sid="DemoPasswordRead",
                effect=iam.Effect.ALLOW,
                actions=["secretsmanager:GetSecretValue"],
                resources=[
                    f"arn:aws:secretsmanager:{self.region}:{self.account}"
                    f":secret:cms-{_device_farm_stage}-demo-user-password-??????"
                ],
            ),
        ]

        # The one new IAM statement this spec adds. Attached to the main_api
        # execution role after its construction below.
        #
        # NO DynamoDB statement accompanies it. The feed-cache table is covered
        # by the existing AppAccess grant on `table/*` for every action the
        # proxy could need, and no code reads or writes that cache yet
        # (connected_services_proxy.py has zero DynamoDB references), so the
        # only additional action a cache would want is BatchWriteItem. Granting
        # it now would be privilege with no reachable consumer — the shape CVX's
        # Tier 2 agent shipped with live bedrock:InvokeModel grants and no
        # caller. Its ABSENCE is asserted by
        # test_no_batchwriteitem_grant_without_a_consumer; whichever task
        # implements the cache write owns both the grant and that test.
        _cs_secret_read_statement = iam.PolicyStatement(
            sid="ConnectedServicesSubscriberSecretRead",
            effect=iam.Effect.ALLOW,
            actions=["secretsmanager:GetSecretValue"],
            # The `-??????` suffix wildcard is REQUIRED, not defensive — the
            # same finding this file already records at its other secret grant,
            # where omitting it cost a prod deploy. Secrets Manager appends a
            # 6-character random suffix at creation and IAM ARN matching has no
            # implicit trailing wildcard, so the suffix-less ARN authorises
            # NOTHING: GetSecretValue returns AccessDeniedException against the
            # real secret. Scoped to this ONE secret — a `cms-{stage}-*` prefix
            # would grant read on every CMS secret on the stage.
            resources=[
                f"arn:aws:secretsmanager:{self.region}:{self.account}:secret:"
                f"{_cs_subscriber_secret_name}-??????"
            ],
        )

        # ── Carmaker's connectivity platform (spec 2026-10-26-fleet-connectivity-panel T3.2) ──
        # ``connectivityPlatformUrl`` is CMS's ``CmpFleetApiUrl``-shaped URL
        # (``https://<id>.execute-api.<region>.amazonaws.com/<stage>[/]``).
        # The grant below targets exactly ``GET
        # /fleet/v1/vehicles/*/connectivity`` on that API — fail-closed by
        # construction: a wrongly-shaped URL fails synth, an unset context
        # ships no env var and no execute-api grant, and the grant is on
        # one method only, so a code change that calls a different platform
        # method is denied by IAM.
        _conn_platform_cfg = _parse_connectivity_platform_context(
            self.node.try_get_context("connectivityPlatformUrl")
        )

        fleet_api_kwargs = {
            'runtime': lambda_.Runtime.PYTHON_3_9,
            'handler': 'index.handler',
            'role': lambda_role,
            # follow_symlinks: main_api/cms_platform_runtime is a symlink into shared/ (platform split D6).
            'code': lambda_.Code.from_asset("../modules/cms_ui/source/handlers/main_api",
                                            follow_symlinks=SymlinkFollowMode.ALWAYS),
            'environment': {
                # Platform split D6, M1: this function serves the fleet and platform rows of route_owners.py.
                'ROUTE_OWNER': 'fleet,platform',
                'FLEETS_TABLE_NAME': table_names['fleets'],
                'VEHICLES_TABLE_NAME': table_names['vehicles'],
                'TRIPS_TABLE_NAME': table_names['trips'],
                'TELEMETRY_TABLE_NAME': table_names['telemetry'],
                'SAFETY_EVENTS_TABLE_NAME': table_names['safety_events'],
                'MAINTENANCE_ALERTS_TABLE_NAME': table_names['maintenance_events'],
                'DTC_HISTORY_TABLE_NAME': table_names['dtc_history'],
                # Read by the vehicle-detail hasCampaign projection. MUST be set
                # explicitly: the handler no longer guesses a table name from
                # DEPLOYMENT_STAGE, because that default ("prod") made prod work
                # by accident and silently pointed every other stage at prod's
                # table. See issues/2026-09-02-campaign-guard-queries-wrong-stage-table.
                'CAMPAIGNS_TABLE_NAME': table_names['campaigns'],
                'USER_PREFERENCES_TABLE_NAME': table_names['user_preferences'],
                'DASHBOARD_METRICS_CACHE_TABLE': table_names['dashboard_metrics_cache'],
                'VEHICLE_CERTIFICATES_TABLE_NAME': table_names['vehicle_certificates'],
                'DRIVERS_TABLE_NAME': table_names['drivers'],
                # Enable the main_api driver-self guard: a token carrying
                # custom:driverId and NOT in an operator group is classified as a
                # driver acting on their own behalf and constrained to a
                # self-service allowlist (claim a vehicle). Claim-based (not
                # pool-id based) so it works in the consolidated pool where the
                # iOS app and Fleet UI share one Cognito pool.
                #
                # FAIL CLOSED on deployed stages — see _require_driver_self_guard
                # below. This value is read from the DEPLOYING SHELL's
                # environment, which means any deploy path that does not export it
                # ships the guard OFF with no error and an UPDATE_COMPLETE stack.
                # That is exactly what happened to prod: the fix was committed to
                # config/prod.env on 2026-07-16 and prod was deployed on
                # 2026-07-29, yet the deployed Lambda still read 'false' for 18
                # days because that deploy bypassed the env-extracting Make target.
                # See issues/2026-08-03-prod-driver-self-guard-inert/.
                'DRIVER_SELF_GUARD_ENABLED': _require_driver_self_guard(),
                # 2026-09-02: CMS_SSO_GATED_ADMIN env var removed. Post-env-collapse
                # the pre-env-collapse edge gate is gone, so the "authenticated
                # implies Amazon identity" premise for the groupless→admin promotion
                # no longer holds. The branch that read this env var was deleted from
                # main_api/index.py in the same commit. See
                # issues/2026-09-02-cms-sso-gated-admin-branch-removed/.
                'SERVICE_HISTORY_TABLE_NAME': table_names['service_history'],
                'FLEET_ENROLLMENT_TABLE_NAME': table_names['fleet_enrollment'],
                'VEHICLE_LINK_CODES_TABLE_NAME': vehicle_link_codes_table_name,
                'SUBSCRIPTIONS_TABLE_NAME': f"{storage_prefix}-subscriptions",
                'USER_POOL_ID': self.user_pool.user_pool_id,
                'CLIENT_ID': self.user_pool_client.user_pool_client_id,
                # CS portal app client: main_api's critical-event population read honours its
                # maker groups only for this client's ID tokens (prompt 302).
                'CS_PORTAL_CLIENT_ID': self.cs_portal_backend_client_id,
                # VSA (driver-facing) Cognito pool. Used by /api/v1/driver-users/*
                # routes to show/manage driver Cognito accounts from the CMS UI.
                # Defaults to the in-stack CMS pool — operator + driver share one
                # pool in single-pool deployments (e.g. staging / Tokyo). Override
                # via `-c vsaUserPoolId=...` to point at a SEPARATE driver pool in
                # multi-pool deployments. (Part A 2026-06-16: previously defaulted
                # to '' which fail-closed the driver-account panel when the context
                # was unset — the Tokyo panel error.)
                'VSA_USER_POOL_ID': self.node.try_get_context('vsaUserPoolId') or self.user_pool.user_pool_id,
                'REDIS_ENDPOINT': redis_endpoint if redis_endpoint else '',
                'SIGNAL_CATALOG_TABLE': f'cms-{construct_id.replace("-ui", "").split("-", 1)[-1]}-signal-catalog',
                'MODEL_MANIFEST_TABLE_NAME': f'cms-{construct_id.replace("-ui", "").split("-", 1)[-1]}-model-manifest',
                # Event catalog (DTC/PID + trigger_signal metadata) — drives the
                # Trip Simulator event dropdowns. Without this the handler falls
                # back to `cms-{DEPLOYMENT_STAGE|prod}-event-catalog`, which in a
                # staging account resolves to the non-existent cms-prod table and
                # silently degrades to the hardcoded EVENT_CATALOG (no dtc_code /
                # trigger_signal → blank "Signal: —" in the modal).
                'EVENT_CATALOG_TABLE': f'cms-{construct_id.replace("-ui", "").split("-", 1)[-1]}-event-catalog',
                # DMS API base URL, read by GET /api/v1/dealers (spec
                # 2026-09-02-cms-dms-service-convergence T4.2). Server-side
                # read-through per D3 — the browser never learns this value, so
                # it is deliberately NOT a runtimeConfig key.
                #
                # Empty is a legitimate value and does NOT need to fail the
                # deploy: a stage with no DMS should get a 503 with an
                # explanation from the one route that needs it, not an
                # un-deployable UI stack. Same posture as the `dmsEventBusName`
                # gate in storage_stack.py — no DMS configured, no DMS
                # integration, and the absence is visible rather than silently
                # substituted. The handler fails closed and says why; it never
                # falls back to a hardcoded roster, which is the thing T4.2
                # deleted.
                'DMS_API_ENDPOINT': (
                    self.node.try_get_context('dmsApiEndpoint')
                    or os.environ.get('DMS_API_ENDPOINT', '')
                ).strip(),
                # AVX REST API base URL, read by the FI Action Queue write routes
                # (POST /api/v1/fleet-intelligence/actions/{id}/approve|decline and
                # PUT/DELETE .../approval-rules/...; AVX spec
                # 2026-10-02-fi-action-queue-stage-a, Group 5, decision R4). main_api
                # forwards the operator's own ID token there after its fleet check.
                # Server-side only, like DMS_API_ENDPOINT above: the browser never
                # learns it from this variable (it reads `vsaApiEndpoint` from
                # runtimeConfig for the web chat, a different path).
                #
                # Empty is a supported value: the write routes answer 503
                # `approvals_unavailable` and the reads still work. The handler also
                # refuses anything that is not a plain https:// URL.
                'AVX_API_ENDPOINT': (
                    self.node.try_get_context('avxApiEndpoint')
                    or os.environ.get('AVX_API_ENDPOINT', '')
                ).strip(),
                # ── Connected Services consumer (T2.3a) ──────────────────────
                # Built above; see the block before `fleet_api_kwargs` for why
                # the endpoint import is gated and why the secret name is passed
                # explicitly rather than derived handler-side.
                #
                # NOT `CONNECTED_SERVICES_API_ENDPOINT`, which
                # config/staging.env:207 sets to the placeholder
                # https://api.example.invalid for the separate
                # 2026-09-03-cms-connected-services-portal spec. Two specs
                # sharing one variable is how one team's deploy silently changes
                # another team's runtime.
                'CS_PRODUCER_API_ENDPOINT': _cs_producer_endpoint,
                'CS_SUBSCRIPTION_ID': _cs_subscription_id,
                'CS_SUBSCRIBER_SECRET_NAME': _cs_subscriber_secret_name,
                'CS_FEED_CACHE_TABLE_NAME': _cs_feed_cache_table_name,
                'CS_FEED_CACHE_TTL_SECONDS': _cs_feed_cache_ttl_seconds,
                # ── Device Farm iOS viewer (POC) ────────────────────────────
                # See the block above `fleet_api_kwargs` for the six values and
                # the drift they close. All six default to '' / 'false' so the
                # /api/v1/device-farm/* routes 503 gracefully on stages that
                # have not opted in — closes
                # issues/2026-09-29-device-farm-viewer-config-not-in-cdk/.
                'DEVICE_FARM_ENABLED': _device_farm_enabled,
                'DEVICE_FARM_PROJECT_ARN': _device_farm_project_arn,
                'DEVICE_FARM_DEVICE_ARN': _device_farm_device_arn,
                'DEVICE_FARM_IPA_S3_BUCKET': _device_farm_ipa_bucket,
                'DEVICE_FARM_IPA_S3_KEY': _device_farm_ipa_key,
                'DEVICE_FARM_IPA_UPLOAD_ARN': _device_farm_ipa_upload_arn,
                # § D8 of spec 2026-09-10-cms-fleet-intelligence-adp-consumer.
                # Replicates, inside CDK, an env var an operator had been setting
                # by hand on the deployed Lambda. Any `cdk deploy cms-{stage}-ui`
                # wiped that patch, and for the window between the deploy and the
                # re-patch every /api/v1/charging and /api/v1/tco route 500s —
                # or worse, a stage-derived table name resolves to PROD's table.
                # Derived from construct_id, not from the deploying shell, for the
                # same reason DRIVER_SELF_GUARD_ENABLED above should have been:
                # a deploy path that forgets to export it must not be able to
                # change behaviour silently.
                # Closes issues/2026-09-10-main-api-deployment-stage-env-unset-charging-tco-locations-hit-prod-tables.
                'DEPLOYMENT_STAGE': construct_id.replace("-ui", "").split("-", 1)[-1],
                # Live-plan table: one GetItem per vehicle-detail load, key
                # planDate='roster'/sk=vehicleId, to tell the UI whether the car
                # is on the streaming roster (issue
                # 2026-10-21-vehicle-page-no-tire-pressure).
                'LIVE_PLAN_TABLE_NAME': f"{storage_prefix}-live-plan",
                # Vehicle snapshot table: GetItem on vehicle-detail load,
                # BatchGetItem on vehicles-list load, for precedence values and
                # avgMileage/needsService KPIs.
                # (spec 2026-10-22-vehicle-data-consistency task 5.1 Stage B)
                'VEHICLE_SNAPSHOT_TABLE_NAME': f"{storage_prefix}-vehicle-snapshot",
                # VSS 6.1 units switch time, epoch ms (spec 2026-12-07-vss-6-1-signal-
                # alignment D11, 3D.4b W4): main_api reads a stored value written before
                # it as old units and converts it (vehicle_values.units_switch_ms).
                # Unset context -> no variable -> every value is VSS (fresh deployment).
                # Anything but a 13-digit epoch-ms fails synth ('VSS_UNITS_SWITCH_MS',
                # _vss_units_switch_env; security g3d4b cycle 1 S1).
                **_vss_units_switch_env(self.node.try_get_context('vssUnitsSwitchMs')),
                # Carmaker's connectivity platform (spec
                # 2026-10-26-fleet-connectivity-panel T3.2). Empty when the
                # stage is not configured; the handler reads it with
                # ``connectivity_platform.platform_url`` and returns
                # ``{configured: false}`` when absent, no HTTP call.
                'CONNECTIVITY_PLATFORM_URL': (
                    _conn_platform_cfg["url"] if _conn_platform_cfg else ""
                ),
                # T3.4: campaign-status table — main_api queries by vehicleId and
                # campaignId-index (vehicle-detail hasCampaign + per-vehicle status).
                'VEHICLE_CAMPAIGN_STATUS_TABLE': f'cms-{construct_id.replace("-ui", "").split("-", 1)[-1]}-vehicle-campaign-status',
                # LKS vehicle-state table: one Query per GET .../last-known-state
                # and one Query per vehicle-detail load for SIGNAL# merge (D9).
                # Named cms-{stage}-lks-vehicle-state (no storage prefix) to match
                # the table the lks_stack.py creates.
                # (spec 2026-12-01-fwe-last-known-state, task T4.1)
                'LKS_VEHICLE_STATE_TABLE_NAME': f"cms-{_main_api_stage}-lks-vehicle-state",
                'STATE_TEMPLATES_TABLE_NAME': f"cms-{_main_api_stage}-state-templates",
                # Critical events episodes table: per-vehicle episodes, open markers,
                # and coverage items (SK EP#/OPEN#/COV#).  Named without the
                # storage- prefix (storage_stack.py:2068).
                # Grants live in CriticalEventsRead / CriticalEventRulesRead below.
                'CRITICAL_EVENTS_TABLE_NAME': f"cms-{_main_api_stage}-critical-events",
                # Critical event rules table: Scan-only for GET /api/v1/critical-event-rules.
                'CRITICAL_EVENT_RULES_TABLE_NAME': f"cms-{_main_api_stage}-critical-event-rules",
            },
            'timeout': Duration.seconds(60),
            'memory_size': 1024,
        }

        # Add VPC config if MSK stack provides it (needed for Redis access)
        if self._data_vpc:
            fleet_api_kwargs['vpc'] = self._data_vpc
            fleet_api_kwargs['vpc_subnets'] = ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS)
            if self._data_sg:
                fleet_api_kwargs['security_groups'] = [self._data_sg]

        self.api_functions['fleet'] = lambda_.Function(
            self, "FleetAPIFunction",
            **fleet_api_kwargs
        )

        # Connected Services subscriber-secret read (T2.3a). Attached here
        # rather than inside the AppAccess PolicyDocument above so it lands as
        # its own statement with its own Sid, which is what lets the guard suite
        # assert on it individually instead of on a merged action list.
        lambda_role.add_to_policy(_cs_secret_read_statement)

        # Device Farm viewer statements — same pattern, same reason. Attached
        # after the Lambda construct so CDK synthesises them into a separate
        # `AWS::IAM::Policy` resource (the AppAccess block above is an inline
        # `Policies` entry on the Role itself); both shapes are enumerated by
        # `_role_statements` in the test file, so this stays a Sid lookup.
        # Absence-tested (see `test_ui_stack_device_farm_iam.py`): each Sid
        # must appear exactly once, and each resource list is exact-set-matched.
        for _stmt in _device_farm_policy_statements:
            lambda_role.add_to_policy(_stmt)

        # Live-plan roster read (issue 2026-10-21-vehicle-page-no-tire-pressure).
        # One GetItem per vehicle-detail load, key planDate='roster'/sk=vehicleId,
        # projected to state only.  Condition locks reads to the 'roster'
        # partition key value so a code change cannot widen the scan surface.
        # NOT in _main_api_tables: that managed policy grants writes; this read
        # is intentionally narrower (GetItem only, no index, condition guarded).
        _live_plan_table_name = f"{storage_prefix}-live-plan"
        _live_plan_arn = (
            f"arn:aws:dynamodb:{self.region}:{self.account}"
            f":table/{_live_plan_table_name}"
        )
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                sid="LivePlanRosterRead",
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:GetItem"],
                resources=[_live_plan_arn],
                conditions={
                    "ForAllValues:StringEquals": {
                        "dynamodb:LeadingKeys": ["roster"],
                    }
                },
            )
        )

        # Carmaker's connectivity platform (spec
        # 2026-10-26-fleet-connectivity-panel T3.2). Attached here, not inside
        # the AppAccess PolicyDocument, so it lands as its own statement with
        # its own Sid — the stack guards assert the Resource exactly, which
        # requires an own statement to match on.
        if _conn_platform_cfg:
            _conn_arn = (
                f"arn:aws:execute-api:{_conn_platform_cfg['region']}"
                f":{self.account}:{_conn_platform_cfg['api_id']}"
                f"/{_conn_platform_cfg['stage']}"
                f"/GET/fleet/v1/vehicles/*/connectivity"
            )
            lambda_role.add_to_policy(
                iam.PolicyStatement(
                    sid="ConnectivityPlatformInvoke",
                    effect=iam.Effect.ALLOW,
                    actions=["execute-api:Invoke"],
                    resources=[_conn_arn],
                )
            )

        # Vehicle snapshot table: GetItem for the vehicle-detail route and
        # BatchGetItem for the vehicles-list summary (spec
        # 2026-10-22-vehicle-data-consistency, task 5.1 Stage B).
        # NOT in _main_api_tables: that managed policy grants writes
        # (PutItem, UpdateItem, DeleteItem); the snapshot table is read-only.
        # No /index/* ARN: BatchGetItem does not use indexes.
        _vehicle_snapshot_table_name = f"{storage_prefix}-vehicle-snapshot"
        _vehicle_snapshot_arn = (
            f"arn:aws:dynamodb:{self.region}:{self.account}"
            f":table/{_vehicle_snapshot_table_name}"
        )
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                sid="VehicleSnapshotRead",
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:GetItem", "dynamodb:BatchGetItem"],
                resources=[_vehicle_snapshot_arn],
            )
        )

        # LKS vehicle-state table: Query for GET .../last-known-state route
        # and for the SIGNAL# merge in _build_live_vehicle_state (spec D9).
        # Exactly dynamodb:Query on the table ARN — no index, no PutItem,
        # no UpdateItem; the ingest Lambda (cms-{stage}-lks stack) owns
        # writes.  Test: test_ui_stack_lks_read.py.
        # (spec 2026-12-01-fwe-last-known-state, task T4.1)
        _lks_vehicle_state_table_name = f"cms-{_main_api_stage}-lks-vehicle-state"
        _lks_vehicle_state_arn = (
            f"arn:aws:dynamodb:{self.region}:{self.account}"
            f":table/{_lks_vehicle_state_table_name}"
        )
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                sid="LksVehicleStateQuery",
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:Query"],
                resources=[_lks_vehicle_state_arn],
            )
        )
        _lks_state_templates_table_name = f"cms-{_main_api_stage}-state-templates"
        _lks_state_templates_arn = (
            f"arn:aws:dynamodb:{self.region}:{self.account}"
            f":table/{_lks_state_templates_table_name}"
        )
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                sid="LksStateTemplatesRead",
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:GetItem"],
                resources=[_lks_state_templates_arn],
            )
        )

        # Critical events episodes table: exactly Query + GetItem + Scan on the table ARN.
        # No GSI queried by these routes (all queries are on PK vehicleId).
        # NOT in _main_api_tables: that managed policy grants writes
        # (PutItem, UpdateItem, DeleteItem); the episodes table is read-only
        # here (write path belongs to the engine role, S2).
        # Test: test_ui_stack_critical_events_grant.py.
        # (spec 2026-12-08-critical-events-engine, T4.5)
        _critical_events_table_name = f"cms-{_main_api_stage}-critical-events"
        _critical_events_arn = (
            f"arn:aws:dynamodb:{self.region}:{self.account}"
            f":table/{_critical_events_table_name}"
        )
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                sid="CriticalEventsRead",
                effect=iam.Effect.ALLOW,
                # Scan: the coverage route reads COV# items with one filtered
                # scan rather than a Query per car in scope (decisions.md "Group 4").
                actions=["dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan"],
                resources=[_critical_events_arn],
            )
        )

        # Critical event rules table: Scan-only for GET /api/v1/critical-event-rules.
        # NOT in _main_api_tables: that managed policy grants writes; rules are
        # written only by the seeder role (S1).
        # Test: test_ui_stack_critical_events_grant.py.
        # (spec 2026-12-08-critical-events-engine, T4.5)
        _critical_event_rules_table_name = f"cms-{_main_api_stage}-critical-event-rules"
        _critical_event_rules_arn = (
            f"arn:aws:dynamodb:{self.region}:{self.account}"
            f":table/{_critical_event_rules_table_name}"
        )
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                sid="CriticalEventRulesRead",
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:Scan"],
                resources=[_critical_event_rules_arn],
            )
        )

        # Fleet writes put one vehicle-attributes-changed event (spec 2026-12-17-platform-core-modules, Design § 10).
        # Same statement as data_processing_stack.py's PutVehicleAttributesChangedEvent: default bus only, limited
        # to the contract's source and detail type. Pinned by stacks/tests/test_main_api_attribute_event_grant.py.
        _va_change_event = load_contract()["vehicleAttributes"]["changeEvent"]
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                sid="PutVehicleAttributesChangedEvent",
                effect=iam.Effect.ALLOW,
                actions=["events:PutEvents"],
                resources=[f"arn:aws:events:{self.region}:{self.account}:event-bus/default"],
                conditions={"StringEquals": {"events:source": _va_change_event["source"],
                                             "events:detail-type": _va_change_event["detailType"]}},
            )
        )

        # API Gateway
        # Optional stage access log (API_ACCESS_LOGS in config/<stage>.env). API
        # Gateway writes it through the account's CloudWatch role
        # (apigateway get-account cloudwatchRoleArn); this stack does not create one
        # (cdk.json disableCloudWatchRole), so a stage turning this on needs that
        # account setting first.
        api_deploy_options = None
        if _api_access_logs_enabled(self.node.try_get_context('apiAccessLogs')):
            api_access_log_group = logs.LogGroup(
                self, "CMSAPIAccessLogs",
                log_group_name=f"/aws/apigateway/{construct_id}-api-access",
                retention=logs.RetentionDays.ONE_WEEK,
                removal_policy=RemovalPolicy.DESTROY,
            )
            api_deploy_options = apigateway.StageOptions(
                access_log_destination=apigateway.LogGroupLogDestination(api_access_log_group),
                access_log_format=apigateway.AccessLogFormat.custom(API_ACCESS_LOG_FORMAT),
            )
        self.api = apigateway.RestApi(
            self, "CMSAPI",
            rest_api_name=f"{construct_id}-api",
            description="CMS API Gateway",
            deploy_options=api_deploy_options,
            default_cors_preflight_options=apigateway.CorsOptions(
                allow_origins=apigateway.Cors.ALL_ORIGINS,
                allow_methods=apigateway.Cors.ALL_METHODS,
                allow_headers=["Content-Type", "Authorization"]
            )
        )

        # Gateway Responses — return CORS headers on 4XX/5XX so browsers
        # don't mask auth errors as opaque CORS failures.
        for resp_type in [
            apigateway.ResponseType.DEFAULT_4_XX,
            apigateway.ResponseType.DEFAULT_5_XX,
        ]:
            self.api.add_gateway_response(
                f"GatewayResponse{resp_type.response_type}",
                type=resp_type,
                response_headers={
                    "Access-Control-Allow-Origin": "'*'",
                    "Access-Control-Allow-Headers": "'Content-Type,Authorization'",
                    "Access-Control-Allow-Methods": "'GET,POST,PUT,DELETE,OPTIONS'",
                },
            )
        
        # Cognito Authorizer
        # Trusts the CMS operator pool plus any driver-self / partner pools listed
        # in CMS_EXTRA_USER_POOL_IDS (see cms_extra_pool_ids above). The main_api
        # handler's DRIVER_SELF_POOL_IDS guard constrains those extra pools to a
        # self-service allowlist, so widening the authorizer does NOT widen what a
        # driver token can actually do.
        extra_user_pools = [
            cognito.UserPool.from_user_pool_id(self, f"ExtraUserPool{i}", pid)
            for i, pid in enumerate(cms_extra_pool_ids)
        ]
        cognito_authorizer = apigateway.CognitoUserPoolsAuthorizer(
            self, "CMSCognitoAuthorizer",
            cognito_user_pools=[self.user_pool, *extra_user_pools],
            authorizer_name=f"{construct_id}-cognito-auth"
        )
        
        # API resources - match target-account structure
        api_resource = self.api.root.add_resource("api")
        v1_resource = api_resource.add_resource("v1")
        
        # Use allow_test_invoke=False to prevent per-route Lambda::Permission bloat.
        # A single wildcard permission is added below instead.
        fleet_integration = apigateway.LambdaIntegration(
            self.api_functions['fleet'],
            allow_test_invoke=False
        )
        
        # Single wildcard permission — covers all routes/stages/methods
        self.api_functions['fleet'].add_permission(
            "APIGatewayInvokeAll",
            principal=iam.ServicePrincipal("apigateway.amazonaws.com"),
            source_arn=self.api.arn_for_execute_api()
        )
        
        # Realtime endpoints
        realtime_resource = self.api.root.add_resource("realtime")
        realtime_vehicles = realtime_resource.add_resource("vehicles")
        realtime_vehicles.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        realtime_trips = realtime_resource.add_resource("trips")
        realtime_trips.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        
        # IoT endpoint
        iot_endpoint = self.api.root.add_resource("discover-iot-endpoint")
        iot_endpoint.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        
        # Core v1 endpoints — kept explicit to stay within Lambda policy size limit
        # Additional routes (subscriptions, users, drivers, etc.) are handled by
        # the /api/v1/{proxy+} resource created outside CDK via API Gateway API.
        fleets_resource = v1_resource.add_resource("fleets")
        fleets_resource.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        fleets_resource.add_method("POST", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        fleet_id_resource = fleets_resource.add_resource("{fleetId}")
        fleet_id_resource.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        fleet_vehicles = fleet_id_resource.add_resource("vehicles")
        fleet_vehicles.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)

        vehicles_resource = v1_resource.add_resource("vehicles")
        vehicles_resource.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        vehicles_resource.add_method("POST", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        vehicle_locations = vehicles_resource.add_resource("locations")
        vehicle_locations.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        vehicle_id_resource = vehicles_resource.add_resource("{vehicleId}")
        vehicle_id_resource.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        vehicle_trips = vehicle_id_resource.add_resource("trips")
        vehicle_trips.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        trip_id_resource = vehicle_trips.add_resource("{tripId}")
        trip_id_resource.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        vehicle_safety = vehicle_id_resource.add_resource("safety-alerts")
        vehicle_safety.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        vehicle_maintenance = vehicle_id_resource.add_resource("maintenance-alerts")
        vehicle_maintenance.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)

        trips_resource = v1_resource.add_resource("trips")
        trips_resource.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        safety_alerts = v1_resource.add_resource("safety-alerts")
        safety_alerts.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        maintenance_alerts = v1_resource.add_resource("maintenance-alerts")
        maintenance_alerts.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)

        dashboard_resource = v1_resource.add_resource("dashboard")
        dashboard_metrics = dashboard_resource.add_resource("metrics")
        dashboard_metrics.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        dashboard_comparison = dashboard_resource.add_resource("fleet-comparison")
        dashboard_comparison.add_method("GET", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)

        # ── Fleet Intelligence API (spec 2026-09-02-cms-fleet-intelligence-v1) ──
        # A SEPARATE handler from main_api (which this spec may not edit). Reads the
        # vehicles table and read/writes pm_plans. Its own least-privilege role
        # rather than reusing main_api's broad role. One resource subtree, not seven
        # top-level paths (§ D2, R2), every method Cognito-authorized.
        #
        # v1.1 (spec 2026-09-10-cms-fleet-intelligence-adp-consumer § D4): cost rows
        # now come from ADP's curated lake over Athena, not from the DDB
        # `vehicle-costs` stub. The DDB grant and the VEHICLE_COSTS_TABLE_NAME env
        # var are both gone; the table construct itself survives in storage_stack.py
        # because its CFN exports are imported by cms-{stage}-flink (see that file's
        # deprecation note and the spec's decisions.md G4-C).
        fi_vehicles_table = table_names['vehicles']
        # Spec 2026-10-05-fi-fleet-health-stage-d D6 (task 7.3): PM plans replace the
        # per-vehicle schedules; the Lambda no longer touches `pm-schedules` (G7-D6).
        fi_pm_plans_table = f"{storage_prefix}-pm-plans"
        fi_cost_actions_table = f"{storage_prefix}-cost-actions"
        fi_groundings_table = f"{storage_prefix}-vehicle-groundings"

        # Stage string, derived the same way the neighbouring env vars derive it
        # (`SIGNAL_CATALOG_TABLE`, `EVENT_CATALOG_TABLE`): cms-staging-ui -> staging.
        fi_stage = construct_id.replace("-ui", "").split("-", 1)[-1]
        # Agent 2's findings for the Service page's Health findings tab (spec D7):
        # AVX's findings table in this region, read only through its `by_fleet` index.
        fi_avx_findings_table = f"vsa-{fi_stage}-avx-findings"

        def _ddb_arns(name):
            base = Stack.of(self).format_arn(
                service="dynamodb", resource="table", resource_name=name
            )
            return [base, f"{base}/index/*"]

        # ── DO NOT ADD `role_name=` HERE WITHOUT READING THIS ──────────────────
        # Deliberately has NO explicit `role_name`, so the physical name carries a
        # CDK-generated suffix (currently
        # `cms-staging-ui-FleetIntelligenceRole18594AC3-2bC21ilVPEkD`).
        #
        # An explicit `role_name` IS the durable fix, and it is a filed P1
        # follow-on — but adding it here **alone is worse than leaving it**, and
        # that is the non-obvious part:
        #
        # ADP's Lake Formation grants are pinned to this role's ARN, threaded as
        # `ADP_CMS_CONSUMER_ROLE_ARN` into `adp-staging-foundation-governance`.
        # Setting `role_name` forces a CloudFormation **replacement** of the role,
        # which orphans every grant against the old ARN. The Fleet Intelligence
        # Cost surfaces then return 500 `AthenaCursorError` until ADP is
        # redeployed against the new ARN.
        #
        # So committing `role_name` without deploying it in the same sitting arms
        # a trap: the NEXT person to deploy `cms-staging-ui` for any unrelated
        # reason breaks the Cost surfaces and has no idea why. Granting ahead does
        # not help — Lake Formation rejects a grant to a principal that does not
        # exist yet.
        #
        # The required sequence, all in one sitting, with someone watching:
        #   1. add `role_name` here  ->  deploy `cms-staging-ui` (Cost 500s from here)
        #   2. repoint `ADP_CMS_CONSUMER_ROLE_ARN` to the new stable ARN
        #      ->  deploy `adp-staging-foundation-governance`
        #   3. re-verify all four FI routes (cpm, cpm/outliers, lifecycle, pm)
        #
        # Rationale and the empirical proof that the grants must target the ROLE
        # (not `:root` — CMS and ADP are the same account, where `:root` confers
        # nothing on an individual IAM role) are in
        # `.kiro/specs/2026-09-10-cms-fleet-intelligence-adp-consumer/decisions.md`.
        fleet_intelligence_role = iam.Role(
            self, "FleetIntelligenceRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                )
            ],
        )
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan", "dynamodb:BatchGetItem"],
            resources=_ddb_arns(fi_vehicles_table),
        ))
        # FiPmPlansTableAccess and AvxFindingsByFleetQuery moved to
        # FleetIntelligenceHealthPolicy (G7F1.6 / W1, see the ADP fleet-health section).
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="FiCostActionsTableAccess",
            actions=[
                "dynamodb:PutItem",
                "dynamodb:GetItem",
                "dynamodb:Query",
                # dynamodb:Scan removed (W3): cross-fleet GET now queries
                # record_kind-created_at-index instead of scanning the table.
            ],
            resources=_ddb_arns(fi_cost_actions_table),
        ))
        # Groundings table: write standing (PutItem/UpdateItem for grounding and
        # return-to-service), lookup (GetItem), and open-groundings count (Query
        # on the sparse GSI open-groundings-index).  No Scan: § G6-8 explicitly
        # forbids it; fleet-scoped reads always go through the GSI or the PK.
        # No Delete: return-to-service uses UpdateItem (REMOVE openFleetId).
        # No `table/*` wildcard: index is named explicitly so a new index added
        # later does not silently inherit write access.
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="FiGroundingsTableAccess",
            actions=[
                "dynamodb:GetItem",
                "dynamodb:PutItem",
                "dynamodb:UpdateItem",
                "dynamodb:Query",
            ],
            resources=[
                Stack.of(self).format_arn(
                    service="dynamodb", resource="table",
                    resource_name=fi_groundings_table
                ),
                Stack.of(self).format_arn(
                    service="dynamodb", resource="table",
                    resource_name=f"{fi_groundings_table}/index/open-groundings-index"
                ),
            ],
        ))

        # ── ADP consumer grants (spec 2026-09-10-... § D4) ────────────────────
        # Eight statements, each with an explicit Sid so the guard suite can
        # assert on them individually. § D4's prose says "six" and then tabulates
        # seven; the eighth is AdpLakeBucketLocation, split out below because
        # GetBucketLocation cannot work where § D4 put it.
        #
        # The Athena workgroup and results bucket are created by
        # cms-{stage}-ui-analytics in us-east-1. This stack is us-west-2 on
        # staging, so it authorizes them by NAME — CloudFormation cannot export a
        # value across Regions. Both sides compute the name from
        # _fleet_intelligence_naming so they cannot drift apart.
        fi_athena_region = fi_naming.ADP_REGION
        fi_workgroup = fi_naming.workgroup_name(fi_stage)
        fi_results_bucket = fi_naming.results_bucket_name(fi_stage, self.account)
        fi_adp_lake_bucket = fi_naming.adp_lake_bucket_name(fi_stage, self.account)
        # Spec 2026-12-15-us-east-1-stage-owner D4: the stage's owner Region keeps its caches at the stage root
        # (unchanged); any other Region writes and prunes under fleet-intelligence/regions/<region>/.
        fi_region, fi_owner_region = _stage_owner.deploying_region_and_owner(Stack.of(self))
        fi_cache_prefix = fi_naming.fi_cache_prefix(fi_owner_region, fi_region)
        fi_cache_location = fi_naming.fi_cache_location(
            fi_stage, self.account, fi_owner_region, fi_region)

        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="AthenaWorkgroupAccess",
            actions=[
                "athena:StartQueryExecution",
                "athena:GetQueryExecution",
                "athena:GetQueryResults",
            ],
            resources=[
                f"arn:aws:athena:{fi_athena_region}:{self.account}:workgroup/{fi_workgroup}"
            ],
        ))
        # Bucket-level and object-level actions in one statement is correct here:
        # both ARN forms are present and there is no condition to mis-scope.
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="AthenaResultsBucketAccess",
            actions=[
                "s3:PutObject",
                "s3:GetObject",
                "s3:GetBucketLocation",
                "s3:ListBucket",
            ],
            resources=[
                f"arn:aws:s3:::{fi_results_bucket}",
                f"arn:aws:s3:::{fi_results_bucket}/*",
            ],
        ))
        # The refresh removes superseded view generations (issue
        # 2026-10-06-fi-cache-generations-accumulate). Delete reaches generation
        # objects only: `fi-views-v2/w<window>/<YYYYMMDD…Z-hex>/<kind>/<name>`. The
        # pattern needs a `/2…Z-` segment after the window folder, so it matches no
        # `manifest.json`, the ADP rollup artifact or any Athena query result under
        # the same prefix. Which generations may go (never the manifest's, never a
        # newer one) is the code's rule, `lifecycle_cache.prune`.
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="FiViewGenerationsDelete",
            actions=["s3:DeleteObject"],
            resources=[
                f"arn:aws:s3:::{fi_results_bucket}/{fi_cache_prefix}"
                "_cache/fi-views-v2/w*/2*Z-*/*",
                f"arn:aws:s3:::{fi_results_bucket}/{fi_cache_prefix}"
                "_cache/fi-cost-views-v1/w*/2*Z-*/*",
                # Spec 2026-10-05-fi-recall-warranty-stage-c § G6-1: recall and
                # warranty caches use recall_views_root()/warranty_views_root().
                # Those roots have no w{window}/ folder; the layout is
                # _cache/fi-recall-views-v1/{generation}/{kind}/{name}.json.gz
                # so the delete pattern must skip the w* segment entirely.
                f"arn:aws:s3:::{fi_results_bucket}/{fi_cache_prefix}"
                "_cache/fi-recall-views-v1/2*Z-*/*",
                f"arn:aws:s3:::{fi_results_bucket}/{fi_cache_prefix}"
                "_cache/fi-warranty-views-v1/2*Z-*/*",
            ] + [
                # Spec 2026-10-05-fi-fleet-health-stage-d D4 (task 7.3): one root per
                # health view group, laid out like the recall root.
                f"arn:aws:s3:::{fi_results_bucket}/{fi_cache_prefix}"
                f"_cache/fi-health-{group}-v1/2*Z-*/*"
                for group in ("faults", "pm", "findings")
            ] + [
                # Spec 2026-10-06-fi-rebalancing-stage-e G7E-D2 (task 7.2): rebalance root
                # published and pruned like the health groups (same layout, no w* segment).
                # b-W2: without this, lifecycle_cache.prune silently fails from day 2.
                f"arn:aws:s3:::{fi_results_bucket}/{fi_cache_prefix}"
                "_cache/fi-rebalance-v1/2*Z-*/*",
            ],
        ))
        # Object reads on exactly the five shared products' curated prefixes,
        # plus the one dimension table the ADP rollup joins (dimensions/vins).
        # Never the whole `dimensions/` prefix: it also holds `customers` (PII).
        # § D4 also lists s3:GetBucketLocation here — deliberately omitted: it is
        # a bucket-level action and authorizes nothing against a `.../*` ARN.
        # Granting a bucket action on an object ARN is the defect
        # 2026-09-01-dms-customer-master-adp shipped with all tests green and
        # found only by reading the synthesized template. It lives in
        # AdpLakeBucketLocation below.
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="AdpLakeS3Read",
            actions=["s3:GetObject"],
            resources=[
                f"arn:aws:s3:::{fi_adp_lake_bucket}/curated/{product}/*"
                for product in fi_naming.ADP_PRODUCTS
            ] + [
                f"arn:aws:s3:::{fi_adp_lake_bucket}/dimensions/{table}/*"
                for table in fi_naming.ADP_DIMENSION_TABLES
            ],
        ))
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="AdpLakeS3List",
            actions=["s3:ListBucket"],
            resources=[f"arn:aws:s3:::{fi_adp_lake_bucket}"],
            conditions={
                "StringLike": {
                    "s3:prefix": list(fi_naming.curated_prefixes(fi_stage))
                    + list(fi_naming.dimension_prefixes(fi_stage))
                }
            },
        ))
        # Athena calls GetBucketLocation before reading any object. Unconditioned
        # on purpose: s3:prefix is only populated for List operations, so a
        # conditioned GetBucketLocation never matches and the query fails.
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="AdpLakeBucketLocation",
            actions=["s3:GetBucketLocation"],
            resources=[f"arn:aws:s3:::{fi_adp_lake_bucket}"],
        ))
        # ADP's lake is SSE-KMS. Without this the read fails with a KMS
        # AccessDenied after every unit test has passed.
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="AdpLakeKmsDecrypt",
            actions=["kms:Decrypt", "kms:DescribeKey"],
            resources=[f"arn:aws:kms:{fi_athena_region}:{self.account}:key/*"],
            conditions={
                "StringEquals": {
                    "kms:ViaService": f"s3.{fi_athena_region}.amazonaws.com"
                }
            },
        ))
        # One catalog ARN + one database + one table wildcard per product, plus
        # the dimensions database and its `vins` table by name (not `/*`: the
        # database also holds `customers`, which is PII).
        # Never `database/*`: that widening passes any "at least one in-scope
        # resource" check while granting metadata read across every ADP domain.
        fi_dimensions_db = fi_naming.adp_database_name(
            fi_stage, fi_naming.ADP_DIMENSIONS_DATABASE
        )
        fi_cms_ingest_db = fi_naming.adp_database_name(
            fi_stage, fi_naming.ADP_CMS_INGEST_DATABASE
        )
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="AdpGlueMetadataRead",
            actions=[
                "glue:GetDatabase",
                "glue:GetTable",
                "glue:GetTables",
                "glue:GetPartitions",
            ],
            resources=(
                [f"arn:aws:glue:{fi_athena_region}:{self.account}:catalog"]
                + [
                    f"arn:aws:glue:{fi_athena_region}:{self.account}:database/"
                    f"{fi_naming.adp_database_name(fi_stage, product)}"
                    for product in fi_naming.ADP_PRODUCTS
                ]
                + [
                    f"arn:aws:glue:{fi_athena_region}:{self.account}:table/"
                    f"{fi_naming.adp_database_name(fi_stage, product)}/*"
                    for product in fi_naming.ADP_PRODUCTS
                ]
                + [
                    f"arn:aws:glue:{fi_athena_region}:{self.account}:database/"
                    f"{fi_dimensions_db}"
                ]
                + [
                    f"arn:aws:glue:{fi_athena_region}:{self.account}:table/"
                    f"{fi_dimensions_db}/{table}"
                    for table in fi_naming.ADP_DIMENSION_TABLES
                ]
                # cms_ingest: the database and each table by name (never `/*`;
                # see ADP_CMS_INGEST_TABLES). CMS→ADP stage 2 task 3.11.
                + [
                    f"arn:aws:glue:{fi_athena_region}:{self.account}:database/"
                    f"{fi_cms_ingest_db}"
                ]
                + [
                    f"arn:aws:glue:{fi_athena_region}:{self.account}:table/"
                    f"{fi_cms_ingest_db}/{table}"
                    for table in fi_naming.ADP_CMS_INGEST_TABLES
                ]
            ),
        ))
        # lakeformation:GetDataAccess does not support resource-level scoping.
        # Actual containment is the Lake Formation grant on ADP's side (five
        # databases plus dimensions.vins, SELECT+DESCRIBE, no grant option) plus
        # the Glue and S3 statements above. Same rationale CVX records for its
        # Tier 2 role.
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="LakeFormationGetDataAccess",
            actions=["lakeformation:GetDataAccess"],
            resources=["*"],
        ))

        # ── ADP fleet-health grants (spec 2026-10-05-fi-fleet-health-stage-d D4/D6,
        # task 7.3) ─────────────────────────────────────────────────────────────────
        # The hourly health refresh reads three views in `adp_{stage}_fleet_health`
        # (vehicle_fault_status, fault_fleet_summary, pm_vehicle_status) and the
        # managed-fleet coverage from `adp_{stage}_cms_ingest.vin_cms_fleet`. Athena runs
        # a view with the caller's permissions, so the role also needs what the views
        # read: the fleet-health base tables (fleet_fault_events, fault_codes, the
        # parameters tables) and the six cms_ingest objects ADP grants this role BY NAME
        # (ADP `fleet_health_stack.py` § 7b) — never a cms_ingest wildcard, which would
        # reach `vehicle_state` (vehicle location) and the raw Firehose staging table.
        # The other sources (fleet_ops, vehicle_identity, service_records, DMS
        # repair_orders) are granted above. Lake Formation holds the data grants; these
        # are the IAM halves. Never `restricted/` (the planted answer keys).
        fi_fleet_health_db = fi_naming.adp_database_name(fi_stage, "fleet_health")
        fi_cms_ingest_db = fi_naming.adp_database_name(fi_stage, "cms_ingest")
        fi_cms_ingest_tables = (
            "vin_cms_fleet", "vehicles", "fleets", "fleet_enrollment",
            "pm_plans", "pm_operator_completions",
        )
        # Iceberg data of the cms_ingest base tables (views hold no data).
        fi_cms_ingest_data_tables = ("vehicles", "fleets", "fleet_enrollment", "pm_plans")
        fi_fleet_health_prefixes = (
            "curated/fleet_fault_events/",
            "config/fleet_health/",
        ) + tuple(f"curated/cms-ingest/{t}/" for t in fi_cms_ingest_data_tables)
        # G7F1.6 (W1): ADP's FleetHealthStack attaches CmsFiThreadReadPolicy (313 chars)
        # to the FI role inline. The inline was 9,872 chars (55 under IAM's 10,240 cap),
        # past CDK's 10,000 split threshold — no room for the next statement. Move the
        # five stage-D grants here as a named managed policy (6,144-char limit, guarded
        # by test_fi_role_inline_and_health_policy_fit_iam_limits).
        iam.ManagedPolicy(
            self, "FleetIntelligenceHealthPolicy",
            description="FI stage-D health grants (G7F1.6: IAM inline budget)",
            roles=[fleet_intelligence_role],
            statements=[
                iam.PolicyStatement(
                    sid="FiPmPlansTableAccess",
                    actions=[
                        "dynamodb:GetItem", "dynamodb:Query",
                        "dynamodb:PutItem", "dynamodb:UpdateItem",
                    ],
                    resources=[
                        Stack.of(self).format_arn(
                            service="dynamodb", resource="table",
                            resource_name=fi_pm_plans_table,
                        ),
                    ],
                ),
                iam.PolicyStatement(
                    sid="AvxFindingsByFleetQuery",
                    actions=["dynamodb:Query"],
                    resources=[
                        Stack.of(self).format_arn(
                            service="dynamodb", resource="table",
                            resource_name=f"{fi_avx_findings_table}/index/by_fleet",
                        ),
                    ],
                ),
                iam.PolicyStatement(
                    sid="AdpFleetHealthGlueRead",
                    actions=[
                        "glue:GetDatabase", "glue:GetTable",
                        "glue:GetTables", "glue:GetPartitions",
                    ],
                    resources=(
                        [f"arn:aws:glue:{fi_athena_region}:{self.account}:catalog"]
                        + [f"arn:aws:glue:{fi_athena_region}:{self.account}:database/{fi_fleet_health_db}"]
                        + [f"arn:aws:glue:{fi_athena_region}:{self.account}:table/{fi_fleet_health_db}/*"]
                        + [f"arn:aws:glue:{fi_athena_region}:{self.account}:database/{fi_cms_ingest_db}"]
                        + [
                            f"arn:aws:glue:{fi_athena_region}:{self.account}:table/{fi_cms_ingest_db}/{t}"
                            for t in fi_cms_ingest_tables
                        ]
                    ),
                ),
                iam.PolicyStatement(
                    sid="AdpFleetHealthS3Read",
                    actions=["s3:GetObject"],
                    resources=[
                        f"arn:aws:s3:::{fi_adp_lake_bucket}/{prefix}*"
                        for prefix in fi_fleet_health_prefixes
                    ],
                ),
                iam.PolicyStatement(
                    sid="AdpFleetHealthS3List",
                    actions=["s3:ListBucket"],
                    resources=[f"arn:aws:s3:::{fi_adp_lake_bucket}"],
                    conditions={
                        "StringLike": {
                            "s3:prefix": [
                                p for prefix in fi_fleet_health_prefixes
                                for p in (prefix.rstrip("/"), f"{prefix}*")
                            ],
                        },
                    },
                ),
            ],
        )

        # ── Population / maker-track grants (G8-D2, G8-D6, task 8.2) ───────────
        # Kept as a separate ManagedPolicy (not in the inline) so the inline +
        # ADP's CmsFiThreadReadPolicy attachment still fits under IAM's 10,240-char
        # cap (guarded by test_fi_role_inline_and_health_policy_fit_iam_limits).
        #
        # ADP's CmsFiThreadReadPolicy already grants GetItem and Query on the
        # digital-thread table to this role (fleet_health_stack.py § 7b).
        # No digital-thread statement here; one owner, no duplicate.
        fi_avx_investigations_table = f"vsa-{fi_stage}-avx-investigations"
        fi_engineering_db = fi_naming.adp_database_name(fi_stage, "engineering")
        fi_ota_campaigns_db = fi_naming.adp_database_name(fi_stage, "ota_campaigns")
        _ENGINEERING_TABLES = (
            "fault_patterns", "quality_signals", "digital_thread",
            "vehicle_build_components",
            "fault_population_rates", "parameters",
            # FI stage D 9.3: ADP 9.1's recall views read it (the received view unions it,
            # recall_vehicle_status joins it for the lot rule), and a standard view resolves
            # as the caller, so the hourly recall refresh needs it. vehicle_build_components
            # (above) is the views' other engineering base table. LF is ADP's half
            # (governance's engineering share). Pinned by test_ui_stack_fi_recall_engineering.py.
            "recall_campaigns_issued",
        )
        fi_maker_s3_prefixes = (
            # All curated engineering data (fault_patterns, digital_thread,
            # vehicle_build_components) and views whose base tables live here.
            "curated/engineering/",
            # Engineering parameters table lives in config/, not curated/.
            "config/engineering/",
            # Generated OTA campaigns product.
            "curated/ota_campaigns/",
        )
        iam.ManagedPolicy(
            self, "FleetIntelligenceMakerPolicy",
            description="FI maker-track grants: AVX investigations, engineering, ota_campaigns",
            roles=[fleet_intelligence_role],
            statements=[
                iam.PolicyStatement(
                    sid="AvxFindingsByFindingKeyQuery",
                    actions=["dynamodb:Query"],
                    resources=[
                        Stack.of(self).format_arn(
                            service="dynamodb", resource="table",
                            resource_name=f"{fi_avx_findings_table}/index/by_finding_key",
                        ),
                    ],
                ),
                iam.PolicyStatement(
                    sid="AvxInvestigationsGetItem",
                    actions=["dynamodb:GetItem"],
                    resources=[
                        Stack.of(self).format_arn(
                            service="dynamodb", resource="table",
                            resource_name=fi_avx_investigations_table,
                        ),
                    ],
                ),
                # ota_campaigns_issued exists only as a DDB table in ADP
                # (fleet_health_stack.py:744); there is no Glue/Iceberg copy.
                # Read cross-region; ADP owns the table.
                iam.PolicyStatement(
                    sid="OtaCampaignsIssuedScan",
                    actions=["dynamodb:Scan"],
                    resources=[
                        f"arn:aws:dynamodb:{fi_athena_region}:{self.account}:table"
                        f"/adp-{fi_stage}-ota-campaigns-issued"
                    ],
                ),
                iam.PolicyStatement(
                    sid="AdpEngineeringGlueRead",
                    actions=[
                        "glue:GetDatabase", "glue:GetTable",
                        "glue:GetTables", "glue:GetPartitions",
                    ],
                    resources=(
                        [f"arn:aws:glue:{fi_athena_region}:{self.account}:catalog"]
                        + [f"arn:aws:glue:{fi_athena_region}:{self.account}:database/{fi_engineering_db}"]
                        + [
                            f"arn:aws:glue:{fi_athena_region}:{self.account}:table/{fi_engineering_db}/{t}"
                            for t in _ENGINEERING_TABLES
                        ]
                        + [f"arn:aws:glue:{fi_athena_region}:{self.account}:database/{fi_ota_campaigns_db}"]
                        + [f"arn:aws:glue:{fi_athena_region}:{self.account}:table/{fi_ota_campaigns_db}/ota_campaigns"]
                        # fleet_ops and vehicle_identity already granted via
                        # AdpGlueMetadataRead (ADP_PRODUCTS). No duplication here.
                    ),
                ),
                iam.PolicyStatement(
                    sid="AdpEngineeringS3Read",
                    actions=["s3:GetObject"],
                    resources=[
                        f"arn:aws:s3:::{fi_adp_lake_bucket}/{prefix}*"
                        for prefix in fi_maker_s3_prefixes
                    ],
                ),
                iam.PolicyStatement(
                    sid="AdpEngineeringS3List",
                    actions=["s3:ListBucket"],
                    resources=[f"arn:aws:s3:::{fi_adp_lake_bucket}"],
                    conditions={
                        "StringLike": {
                            "s3:prefix": [
                                p for prefix in fi_maker_s3_prefixes
                                for p in (prefix.rstrip("/"), f"{prefix}*")
                            ],
                        },
                    },
                ),
            ],
        )

        # ── Rebalancing grants (spec 2026-10-06-fi-rebalancing-stage-e G7E-D8) ────
        # Kept as a named ManagedPolicy because the FI inline is nearly full
        # (guarded by test_fi_role_inline_and_health_policy_fit_iam_limits).
        #
        # dynamodb:Attributes condition semantics verified from:
        # https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_examples_dynamodb_attributes.html
        # ForAllValues:StringEquals restricts UpdateItem to the listed attributes;
        # applied only to UpdateItem (PutItem replaces the whole item and ignores
        # the condition — IAM policy validation check DYNAMODB_REPLACE_OPERATION_WITH_ATTRIBUTES).
        fi_fleet_rebalance_db = fi_naming.adp_database_name(fi_stage, "fleet_rebalance")
        # Named Glue tables in adp_{stage}_fleet_rebalance that the refresh and
        # read routes touch (no table/* wildcard per G7E-D8).
        _FR_GLUE_TABLES = (
            # Views (body-only): no S3 data of their own.
            "vehicle_utilization_daily",
            "move_outcomes",
            # Spec 9.2 G9-D4: depot utilization view (view; body-only).
            "depot_utilization_daily",
            # Snapshot tables at curated/fleet_rebalance/.
            "supply_demand_gaps_snapshot",
            # Base tables at curated/fleet_bookings/.
            "fleet_bookings_forecast",
            "fleet_bookings_parameters",
            "bookings_runs",
            "vehicle_days",
            "booking_requests",
        )
        # S3 data prefixes for the tables above.  Views have no data; their
        # bases are in curated/fleet_bookings/.  Snapshot lives in
        # curated/fleet_rebalance/.  Neither is under restricted/ (G7E-D8).
        # Two cms_ingest prefixes added for the move_outcomes view bases (b-C3):
        # Athena resolves views as the caller, so the FI role needs s3:GetObject
        # on the base tables' data.  ADP's LF half is already granted.
        # Spec 9.2 G9-D4: depot_utilization_daily reads fleet_ops.trips (view),
        # which reads fleet_ops_history.trips as its generated-history UNION side.
        # fleet_ops_history/trips/ added here so the FI role can read that base
        # table's data.  Glue metadata is in AdpFleetOpsHistoryGlueRead below.
        _fi_fleet_rebalance_prefixes = (
            "curated/fleet_rebalance/",
            "curated/fleet_bookings/",
            "curated/cms-ingest/vehicle_moves/",
            "curated/cms-ingest/fleet_locations/",
            # Spec 9.2: depot_utilization_daily's grounding exclusion.
            "curated/cms-ingest/vehicle_groundings/",
            "curated/fleet_ops_history/trips/",
        )
        # fleet_ops_history database (spec 9.2 G9-D4): the generated-history
        # side of fleet_ops.trips.  Absent from governance_stack._CMS_SHARE_DATABASES
        # (research Q3); named-table grant only, never the database wildcard.
        fi_fleet_ops_history_db = fi_naming.adp_database_name(fi_stage, "fleet_ops_history")
        fi_fleet_locations_table = f"{storage_prefix}-fleet-locations"
        fi_vehicle_moves_table = f"{storage_prefix}-vehicle-moves"
        # Which fleets have rebalancing: the fleet record's `fleetType` (issue
        # 2026-10-21-fi-rebalance-fleets-by-type). Same table main_api reads.
        fi_fleets_table = table_names['fleets']
        fi_avx_actions_table = f"vsa-{fi_stage}-avx-actions"
        # Rule-approved moves (stage E Group 8, U6; AVX spec group8-notes G8-D1..D5).
        # The AVX auto-approver's role has a fixed name (vsa-tier2-stack.ts
        # `vsa-{stage}-avx-auto-approver-{region}`, region-suffixed). This assumes AVX deploys in
        # the same account and region as CMS; otherwise the name matches no role and the
        # internal route admits nobody (closed, not open).
        fi_avx_approval_rules_table = f"vsa-{fi_stage}-avx-approval-rules"
        fi_avx_auto_approver_role_arn = (
            f"arn:aws:iam::{self.account}:role/vsa-{fi_stage}-avx-auto-approver-{self.region}"
        )
        # The sim-operator's role (AVX infrastructure/lib/vsa-tier2-stack.ts names it
        # `vsa-${stage}-avx-sim-operator-${region}`, region-suffixed). This assumes AVX
        # deploys in the same account and region as CMS (closed, not open).
        fi_avx_sim_operator_role_arn = (
            f"arn:aws:iam::{self.account}:role/vsa-{fi_stage}-avx-sim-operator-{self.region}"
        )
        # The AVX Tier 2 role (AVX vsa-tier2-stack.ts: `vsa-${stage}-tier2-scheduler-${region}`,
        # the investigation job's Lambda role). Spec 2026-11-10-quality-agent-sovd-reads D1:
        # the only caller of the maker diagnostic-reads routes.
        fi_avx_tier2_role_arn = (
            f"arn:aws:iam::{self.account}:role/vsa-{fi_stage}-tier2-scheduler-{self.region}"
        )
        # Maker diagnostic reads (same spec D5): the FI Lambda publishes read-only SOVD
        # requests and writes their command rows. iot:Publish is topic-level and can't tell
        # a read from a clear, so the module's allowlist (read_dtcs, read_identity) is the
        # guard; the topic below is the SOVD request path only.
        _fi_commands_table = f"{storage_prefix}-commands"
        iam.ManagedPolicy(
            self, "FleetIntelligenceDiagnosticReadsPolicy",
            description="FI maker diagnostic reads (spec 2026-11-10-quality-agent-sovd-reads D5)",
            roles=[fleet_intelligence_role],
            statements=[
                iam.PolicyStatement(
                    sid="FiMakerReadsPublish",
                    actions=["iot:Publish"],
                    resources=[
                        f"arn:aws:iot:{self.region}:{self.account}:topic/"
                        "cms/commands/things/*/executions/*/sovd/request"
                    ],
                ),
                iam.PolicyStatement(
                    sid="FiMakerReadsCommandsTable",
                    actions=["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"],
                    resources=[Stack.of(self).format_arn(
                        service="dynamodb", resource="table", resource_name=_fi_commands_table,
                    )],
                ),
            ],
        )
        fi_auto_approval_bounds_param = f"/vsa/{fi_stage}/avx/fi-rebalancing/auto-approval-bounds"
        iam.ManagedPolicy(
            self, "FleetIntelligenceRebalancePolicy",
            description="FI stage-E rebalancing grants (G7E-D8: IAM inline budget)",
            roles=[fleet_intelligence_role],
            statements=[
                # fleet-locations: GetItem (Check 4 destination) + Query (list all
                # locations for a fleet, GET /rebalancing/locations).
                iam.PolicyStatement(
                    sid="FiFleetLocationsTableAccess",
                    actions=["dynamodb:GetItem", "dynamodb:Query"],
                    resources=[
                        Stack.of(self).format_arn(
                            service="dynamodb", resource="table",
                            resource_name=fi_fleet_locations_table,
                        ),
                    ],
                ),
                # fleets: GetItem of one fleet's `fleetType` (rebalance_source
                # fleet_has_rebalancing / fleet_rebalance_kind / partition_fleet_kinds).
                # Base table only: no index,
                # no Query or Scan. The table uses the AWS-managed `aws/dynamodb` key, so no
                # KMS statement. An attribute condition (dynamodb:Attributes + Select) was
                # considered and left out: its GetItem semantics aren't documented and a
                # wrong guess would deny every live read, which no synth test can see.
                iam.PolicyStatement(
                    sid="FiFleetsGetItem",
                    actions=["dynamodb:GetItem"],
                    resources=[
                        Stack.of(self).format_arn(
                            service="dynamodb", resource="table",
                            resource_name=fi_fleets_table,
                        ),
                    ],
                ),
                # vehicle-moves: GetItem (replay check) + Query (GET /rebalancing/moves)
                # + PutItem (the transaction's Put via transact_write_items).
                iam.PolicyStatement(
                    sid="FiVehicleMovesTableAccess",
                    actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem"],
                    resources=[
                        Stack.of(self).format_arn(
                            service="dynamodb", resource="table",
                            resource_name=fi_vehicle_moves_table,
                        ),
                    ],
                ),
                # vehicles UpdateItem: the transaction's per-vehicle
                # SET locationId = :to, locationAssignedAt = :now update.
                # Attribute condition limits the update to the primary key plus the
                # two fields the move route writes — nothing else can be changed via
                # this statement (G7E-D8).
                iam.PolicyStatement(
                    sid="FiVehiclesRebalancingUpdateItem",
                    actions=["dynamodb:UpdateItem"],
                    resources=[
                        Stack.of(self).format_arn(
                            service="dynamodb", resource="table",
                            resource_name=fi_vehicles_table,
                        ),
                    ],
                    conditions={
                        # Condition semantics: ForAllValues:StringEquals means every
                        # attribute key in the request must be in this set.
                        # Source: https://docs.aws.amazon.com/IAM/latest/UserGuide/
                        #         reference_policies_examples_dynamodb_attributes.html
                        "ForAllValues:StringEquals": {
                            "dynamodb:Attributes": [
                                "vehicleId",        # partition key
                                "locationId",       # SET by the move transaction
                                "locationAssignedAt",
                            ],
                        },
                    },
                ),
                # AVX actions: GetItem only on the base table; no index, Query or Scan.
                iam.PolicyStatement(
                    sid="FiAvxActionsGetItem",
                    actions=["dynamodb:GetItem"],
                    resources=[
                        Stack.of(self).format_arn(
                            service="dynamodb", resource="table",
                            resource_name=fi_avx_actions_table,
                        ),
                    ],
                ),
                # Glue metadata for fleet_rebalance views + base tables.
                iam.PolicyStatement(
                    sid="AdpFleetRebalanceGlueRead",
                    actions=[
                        "glue:GetDatabase", "glue:GetTable",
                        "glue:GetTables", "glue:GetPartitions",
                    ],
                    resources=(
                        [f"arn:aws:glue:{fi_athena_region}:{self.account}:catalog"]
                        + [f"arn:aws:glue:{fi_athena_region}:{self.account}:database/{fi_fleet_rebalance_db}"]
                        + [
                            f"arn:aws:glue:{fi_athena_region}:{self.account}:table/{fi_fleet_rebalance_db}/{t}"
                            for t in _FR_GLUE_TABLES
                        ]
                    ),
                ),
                # S3 object reads on fleet_rebalance snapshot and fleet_bookings
                # base-table data.  Never restricted/.
                iam.PolicyStatement(
                    sid="AdpFleetRebalanceS3Read",
                    actions=["s3:GetObject"],
                    resources=[
                        f"arn:aws:s3:::{fi_adp_lake_bucket}/{prefix}*"
                        for prefix in _fi_fleet_rebalance_prefixes
                    ],
                ),
                iam.PolicyStatement(
                    sid="AdpFleetRebalanceS3List",
                    actions=["s3:ListBucket"],
                    resources=[f"arn:aws:s3:::{fi_adp_lake_bucket}"],
                    conditions={
                        "StringLike": {
                            "s3:prefix": [
                                p for prefix in _fi_fleet_rebalance_prefixes
                                for p in (prefix.rstrip("/"), f"{prefix}*")
                            ],
                        },
                    },
                ),
                # move_outcomes view bases (b-C3): Athena resolves a view as the caller,
                # so the FI role needs Glue metadata on the two cms_ingest tables that
                # move_outcomes reads.  ADP's Lake Formation half is already granted
                # (fleet_rebalance_stack.py CMS_FI_NEW_CMS_INGEST_TABLES); only IAM was
                # missing.  Never cms_ingest/* (other tables contain PII).
                iam.PolicyStatement(
                    sid="AdpRebalanceMoveOutcomesBasesGlueRead",
                    actions=[
                        "glue:GetDatabase", "glue:GetTable",
                        "glue:GetTables", "glue:GetPartitions",
                    ],
                    resources=(
                        [f"arn:aws:glue:{fi_athena_region}:{self.account}:catalog"]
                        + [f"arn:aws:glue:{fi_athena_region}:{self.account}:database/{fi_cms_ingest_db}"]
                        + [
                            f"arn:aws:glue:{fi_athena_region}:{self.account}:table/{fi_cms_ingest_db}/{t}"
                            # vehicle_groundings: depot_utilization_daily's grounding
                            # exclusion (spec 9.2); the other two are move_outcomes' bases.
                            for t in ("vehicle_moves", "fleet_locations", "vehicle_groundings")
                        ]
                    ),
                ),
                # Spec 9.2 G9-D4: Glue metadata for fleet_ops_history.trips.
                # depot_utilization_daily reads fleet_ops.trips (a view), which UNION ALLs
                # fleet_ops_history.trips as its generated-history side.  Athena resolves
                # views as the caller, so the FI role needs Glue metadata on this base table.
                # fleet_ops_history is absent from governance_stack._CMS_SHARE_DATABASES
                # (research Q3), so a named-table grant is required; never the database
                # wildcard (the database also holds safety_events and service_visit_times
                # which are not needed here).
                iam.PolicyStatement(
                    sid="AdpFleetOpsHistoryGlueRead",
                    actions=[
                        "glue:GetDatabase", "glue:GetTable",
                        "glue:GetTables", "glue:GetPartitions",
                    ],
                    resources=(
                        [f"arn:aws:glue:{fi_athena_region}:{self.account}:catalog"]
                        + [f"arn:aws:glue:{fi_athena_region}:{self.account}:database/{fi_fleet_ops_history_db}"]
                        + [f"arn:aws:glue:{fi_athena_region}:{self.account}:table/{fi_fleet_ops_history_db}/trips"]
                    ),
                ),
                # Group 8 (U6): the internal move route re-reads the rule that approved a
                # move. GetItem on the base table only; no index, Query or Scan.
                iam.PolicyStatement(
                    sid="FiAvxApprovalRulesGetItem",
                    actions=["dynamodb:GetItem"],
                    resources=[
                        Stack.of(self).format_arn(
                            service="dynamodb", resource="table",
                            resource_name=fi_avx_approval_rules_table,
                        ),
                    ],
                ),
                # ...and AVX's auto-approval bounds. One parameter, read only.
                iam.PolicyStatement(
                    sid="FiAutoApprovalBoundsRead",
                    actions=["ssm:GetParameter"],
                    resources=[
                        Stack.of(self).format_arn(
                            service="ssm", resource="parameter",
                            resource_name=fi_auto_approval_bounds_param.lstrip("/"),
                        ),
                    ],
                ),
            ],
        )

        # ── Vehicle-record grants (G8 task 8.1) ──────────────────────────────────────
        # A new managed policy because the FI role's IAM inline budget is full
        # (guarded by test_fi_role_inline_and_health_policy_fit_iam_limits).
        fi_snapshot_table = f"{storage_prefix}-vehicle-snapshot"
        fi_live_plan_table = f"{storage_prefix}-live-plan"
        fi_telemetry_table = table_names['telemetry']
        fi_campaigns_table = table_names['campaigns']
        fi_model_manifest_table = f"cms-{fi_stage}-model-manifest"
        iam.ManagedPolicy(
            self, "FleetIntelligenceVehicleRecordPolicy",
            description="FI vehicle-record grants (G8 task 8.1: IAM inline budget)",
            roles=[fleet_intelligence_role],
            statements=[
                # The record reads the car's own model version row for the resolved attributes view (platform
                # split G3 T4, spec Design § 10): model rows only (pk MODEL#...), base table, GetItem.
                iam.PolicyStatement(
                    sid="ModelManifestModelRowGetItem",
                    actions=["dynamodb:GetItem"],
                    resources=[Stack.of(self).format_arn(
                        service="dynamodb", resource="table",
                        resource_name=fi_model_manifest_table,
                    )],
                    conditions={
                        "ForAllValues:StringLike": {
                            "dynamodb:LeadingKeys": ["MODEL#*"],
                        },
                    },
                ),
                iam.PolicyStatement(
                    sid="VehicleSnapshotGetItem",
                    actions=["dynamodb:GetItem"],
                    resources=[Stack.of(self).format_arn(
                        service="dynamodb", resource="table",
                        resource_name=fi_snapshot_table,
                    )],
                ),
                iam.PolicyStatement(
                    sid="LivePlanRosterGetItem",
                    actions=["dynamodb:GetItem"],
                    resources=[Stack.of(self).format_arn(
                        service="dynamodb", resource="table",
                        resource_name=fi_live_plan_table,
                    )],
                    conditions={
                        "ForAllValues:StringEquals": {
                            "dynamodb:LeadingKeys": ["roster"],
                        },
                    },
                ),
                iam.PolicyStatement(
                    sid="TelemetryLatestQuery",
                    actions=["dynamodb:Query"],
                    resources=[Stack.of(self).format_arn(
                        service="dynamodb", resource="table",
                        resource_name=fi_telemetry_table,
                    )],
                    conditions={
                        "ForAllValues:StringEquals": {
                            "dynamodb:Attributes": [
                                "vehicleId", "timestamp", "source",
                            ],
                        },
                        # StringEquals, not ...IfExists: DynamoDB evaluates dynamodb:Attributes
                        # only when the request names its attributes, so a request with no
                        # Select would return whole items (location included) under IfExists
                        # (IAM Access Analyzer check DYNAMODB_ATTRIBUTES_WITHOUT_SELECT). The
                        # seam passes Select=SPECIFIC_ATTRIBUTES with its projection.
                        "StringEquals": {
                            "dynamodb:Select": "SPECIFIC_ATTRIBUTES",
                        },
                    },
                ),
                iam.PolicyStatement(
                    sid="CampaignsTargetQuery",
                    actions=["dynamodb:Query"],
                    resources=[Stack.of(self).format_arn(
                        service="dynamodb", resource="table",
                        resource_name=f"{fi_campaigns_table}/index/targetArn-index",
                    )],
                ),
            ],
        )

        # ── DMS consumer grants (spec 2026-10-05-fi-recall-warranty-stage-c § G6-6) ─
        # Six tables in `dms_{stage}` (underscore, not hyphen) per fleet-warranty.md
        # § 7.3.  Granted per TABLE (not ALL_TABLES) so new tables added to the
        # lake do not silently inherit read access.
        _dms_db = f"dms_{fi_stage}"
        _DMS_TABLES = (
            "repair_orders", "warranty_candidates", "warranty_terms",
            "parts_inventory", "rooftops", "warranty_claims",
        )
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="DmsGlueMetadataRead",
            actions=[
                "glue:GetDatabase",
                "glue:GetTable",
                "glue:GetTables",
                "glue:GetPartitions",
            ],
            resources=(
                [f"arn:aws:glue:{fi_athena_region}:{self.account}:catalog"]
                + [f"arn:aws:glue:{fi_athena_region}:{self.account}:database/{_dms_db}"]
                + [
                    f"arn:aws:glue:{fi_athena_region}:{self.account}:table/{_dms_db}/{t}"
                    for t in _DMS_TABLES
                ]
            ),
        ))
        # DMS warehouse bucket `dms-{stage}-iceberg-{region}-{account}` uses
        # S3_MANAGED encryption (no KMS grant needed).  Its S3 location is NOT
        # registered with Lake Formation (dms_lake_stack.py contains no
        # lakeformation.RegisterResource call), so Athena's S3 FileIO requires
        # direct IAM S3 access to read and list Iceberg table files.
        # Scoped per TABLE (not bucket-wide) so new tables added to the lake do
        # not silently inherit read access — matches the comment at _DMS_TABLES.
        # Table path: iceberg/dms_{stage}.db/<table>/ per dms_lake_stack.py:772.
        _dms_warehouse = (
            f"dms-{fi_stage}-iceberg-{fi_athena_region}-{self.account}"
        )
        _dms_iceberg_db = f"iceberg/{_dms_db}.db"
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="DmsWarehouseS3Read",
            actions=["s3:GetObject"],
            resources=[
                f"arn:aws:s3:::{_dms_warehouse}/{_dms_iceberg_db}/{t}/*"
                for t in _DMS_TABLES
            ],
        ))
        # Athena calls GetBucketLocation before reading any object; if this is
        # missing the query fails.  GetBucketLocation is a bucket-level action,
        # so it must be on the bucket ARN — putting it in DmsWarehouseS3Read
        # (object ARNs …/<table>/*) authorises nothing.  No condition: like
        # AdpLakeBucketLocation, a conditioned GetBucketLocation never matches.
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="DmsWarehouseBucketLocation",
            actions=["s3:GetBucketLocation"],
            resources=[f"arn:aws:s3:::{_dms_warehouse}"],
        ))
        fleet_intelligence_role.add_to_policy(iam.PolicyStatement(
            sid="DmsWarehouseS3List",
            actions=["s3:ListBucket"],
            resources=[f"arn:aws:s3:::{_dms_warehouse}"],
            conditions={
                "StringLike": {
                    "s3:prefix": [
                        f"{_dms_iceberg_db}/{t}/*" for t in _DMS_TABLES
                    ],
                },
            },
        ))

        fleet_intelligence_fn = lambda_.Function(
            self, "FleetIntelligenceFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="index.handler",
            role=fleet_intelligence_role,
            code=lambda_.Code.from_asset(
                "../services/fleet_intelligence",
                # cms_platform_runtime and platform-contract.json are committed symlinks into shared/ (G3 T4).
                follow_symlinks=SymlinkFollowMode.ALWAYS,
                # `.pytest_cache` matters as much as the rest: without it, a synth
                # run from a tree where pytest has executed bundles ~14 KB of cache
                # into the Lambda, so the asset HASH differs by whether tests were
                # run. That makes deploys non-reproducible and shows up as a
                # spurious code change in `cdk diff`. Found 2026-09-13 while
                # packaging this module by hand for a targeted code update.
                # `.ruff_cache`/`.mypy_cache` are pre-empted for the same reason.
                exclude=[
                    "tests",
                    "**/__pycache__",
                    "*.pyc",
                    ".pytest_cache",
                    ".ruff_cache",
                    ".mypy_cache",
                    # `*.md` added 2026-09-13 (G7): the module gained a README
                    # documenting the ADP read path. Documentation is not runtime
                    # code, and excluding it keeps the asset to the 8 files the
                    # handler actually imports. Distinct in kind from the cache
                    # entries above — a README is deterministic, so it would not
                    # have made the hash vary — but it WOULD have shown up as a
                    # spurious FleetIntelligenceFunction code change in the next
                    # `cdk diff` for no behavioural reason.
                    "*.md",
                ],
            ),
            environment={
                # PM stays on DDB (§ D1). Vehicles is read for the fleetId lookup
                # and for the § D2 redesign's vin filter.
                'VEHICLES_TABLE_NAME': fi_vehicles_table,
                'PM_PLANS_TABLE_NAME': fi_pm_plans_table,
                'AVX_FINDINGS_TABLE_NAME': fi_avx_findings_table,
                # Population routes honour the maker groups only on CS portal ID tokens (prompt 302).
                'CS_PORTAL_CLIENT_ID': self.cs_portal_backend_client_id,
                'COST_ACTIONS_TABLE_NAME': fi_cost_actions_table,
                # Spec 2026-10-05-fi-recall-warranty-stage-c § G6-8.
                'GROUNDINGS_TABLE_NAME': fi_groundings_table,

                # ── ADP consumer (spec 2026-09-10-... § D4) ───────────────────
                # Exactly the nine keys services/fleet_intelligence/ reads.
                # § D4 additionally prescribes ADP_LAKE_BUCKET and ADP_ACCOUNT;
                # both are omitted because no handler code reads either. Seven
                # tests monkeypatch ADP_LAKE_BUCKET, which makes it look
                # load-bearing from the test side, but the CDK builds every lake
                # ARN it needs at synth time so nothing has to travel to the
                # Lambda. Shipping them would be the `Dead VITE vars` shape —
                # config that three separate sessions have since misdescribed
                # because nobody wrote down which mechanism was live.
                'ADP_STAGE': fi_stage,
                'ADP_REGION': fi_athena_region,
                'ATHENA_WORKGROUP': fi_workgroup,
                'ATHENA_OUTPUT_LOC': fi_cache_location,

                # § D6 — provenance envelope. Stage-derived rather than read
                # straight from the deploy shell, with config/<stage>.env able to
                # override: an unset value fails the Lambda closed at cold start,
                # and a WRONG value labels Faker-generated cost figures as
                # measured. Flip prod to 'measured' when § F5's publish blockers
                # clear.
                'ADP_DATA_PROVENANCE': fi_naming.data_provenance(
                    fi_stage, os.environ.get('ADP_DATA_PROVENANCE')
                ),

                # § D2 — default window when the handler does not override.
                'FI_WINDOW_MONTHS': '12',

                # § D4 (spec 2026-09-25-cms-fi-adp-wide-lifecycle) — ADP
                # lifecycle view uses a 36-month window so the full ownership
                # arc (purchase → typical 3-year ownership) is visible.
                # Both the CMS-fleet lifecycle path and adp_rollup read this key.
                # The CPM routes read FI_WINDOW_MONTHS (12 mo) so neither path
                # couples the other's horizon.
                'FI_LIFECYCLE_WINDOW_MONTHS': '36',

                # ── Population / maker track (G8-D2, G8-D6) ─────────────────
                # AVX API for write forwarding (investigations, decision, decline,
                # issue). Empty is safe: the POST routes answer 502 while reads
                # still work.  Same source as main_api's AVX_API_ENDPOINT.
                'AVX_API_ENDPOINT': (
                    self.node.try_get_context('avxApiEndpoint')
                    or os.environ.get('AVX_API_ENDPOINT', '')
                ).strip(),
                # maker._avx_table('AVX_INVESTIGATIONS_TABLE_NAME') — GetItem
                # for investigation detail read (cross-stack: named, not
                # exported, because it is in the AVX account/region boundary).
                'AVX_INVESTIGATIONS_TABLE_NAME': f"vsa-{fi_stage}-avx-investigations",
                # maker._thread_table() — cross-region DDB read (ADP us-east-1).
                # Separate from ADP_REGION for clarity; both are us-east-1.
                'DIGITAL_THREAD_TABLE_NAME': f"adp-{fi_stage}-digital-thread",
                # maker._issued_campaigns_table() — cross-region DDB Scan.
                # G8F1-BW1: ota_campaigns_issued is DDB-only (not in Glue).
                'OTA_CAMPAIGNS_ISSUED_TABLE_NAME': f"adp-{fi_stage}-ota-campaigns-issued",

                # ── Rebalancing (spec 2026-10-06-fi-rebalancing-stage-e G7E-D8) ─
                # fleet-locations: locations Query (GET /rebalancing/locations) and
                # the move route's Check 4 destination existence check.
                'FLEET_LOCATIONS_TABLE_NAME': f"{storage_prefix}-fleet-locations",
                # vehicle-moves: GetItem (replay), PutItem (transaction Put).
                'VEHICLE_MOVES_TABLE_NAME': f"{storage_prefix}-vehicle-moves",
                # AVX actions table (cross-stack, named not exported): GetItem only.
                'AVX_ACTIONS_TABLE_NAME': f"vsa-{fi_stage}-avx-actions",
                # Group 8 (U6): the internal move route's caller, the rule it re-reads,
                # and the bounds parameter (AVX spec group8-notes G8-D3..D5).
                'AVX_APPROVAL_RULES_TABLE_NAME': fi_avx_approval_rules_table,
                'AVX_AUTO_APPROVER_ROLE_ARN': fi_avx_auto_approver_role_arn,
                # Spec 2026-11-02-fi-ground-book-return D10f: the sim-operator groundings
                # route's caller check (internal_groundings.py is_internal_caller).
                'AVX_SIM_OPERATOR_ROLE_ARN': fi_avx_sim_operator_role_arn,
                # Spec 2026-11-10-quality-agent-sovd-reads D1/D5: the diagnostic-reads
                # routes' caller check and the commands table they write.
                'AVX_TIER2_ROLE_ARN': fi_avx_tier2_role_arn,
                'COMMANDS_TABLE_NAME': _fi_commands_table,
                'AVX_AUTO_APPROVAL_BOUNDS_PARAM': fi_auto_approval_bounds_param,
                # CMS fleets table: one GetItem of a fleet's `fleetType` decides whether
                # rebalancing applies (`rental`; every other fleet answers depot). The CMS
                # page decides from the same field, so the two can't disagree (issue
                # 2026-10-21-fi-rebalance-fleets-by-type, which removed the fixed
                # fleet-id env var and its context key).
                'FLEETS_TABLE_NAME': fi_fleets_table,
                # Spec 2026-11-02-fi-ground-book-return D5: the sim-operator-return job
                # reads GetItem on each of these fleet IDs and returns eligible vehicles.
                # The job is a no-op for any fleet whose simOperatorReturnToService is
                # not the boolean True (set by deployment/scripts/set_sim_operator_fleets.py).
                # FiFleetsGetItem (FleetIntelligenceRebalancePolicy) already grants
                # GetItem on the fleets table for rebalancing; no new IAM statement is needed.
                'SIM_OPERATOR_FLEET_IDS': (
                    'demo-lastmile-delivery,demo-field-service,'
                    'demo-city-public,demo-rental-carshare'
                ),
                # ── Vehicle-record reads (G8 task 8.1) ───────────────────────
                'VEHICLE_SNAPSHOT_TABLE_NAME': f"{storage_prefix}-vehicle-snapshot",
                'MODEL_MANIFEST_TABLE_NAME': fi_model_manifest_table,
                'LIVE_PLAN_TABLE_NAME': f"{storage_prefix}-live-plan",
                'TELEMETRY_TABLE_NAME': table_names['telemetry'],
                'CAMPAIGNS_TABLE_NAME': table_names['campaigns'],
                # Spec 2026-11-02-fi-ground-book-return D9b: cancel unused bookings via DMS.
                # Same source as main_api's DMS_API_ENDPOINT; https only (cancel_unused
                # refuses anything that is not https://). Empty = not_configured, no write.
                'DMS_API_ENDPOINT': (
                    self.node.try_get_context('dmsApiEndpoint')
                    or os.environ.get('DMS_API_ENDPOINT', '')
                ).strip(),
            },
            # 900s (Lambda's max), up from 30s, for the scheduled lifecycle
            # cache refresh below: it waits out Athena queue delay (up to 354s
            # observed) across three sequential queries. API Gateway still cuts
            # HTTP callers off at 29s; request-path Athena reads keep
            # adp_source's own 60-poll budget, so they cannot run long.
            # Issue 2026-09-25-fleet-lifecycle-athena-queue-delay-504.
            timeout=Duration.seconds(900),
            # 1024 MB, up from 512: the refresh that re-reads the cost snapshot
            # peaked at 510 MB on 2026-10-28 (issue
            # 2026-10-28-fi-snapshot-refresh-memory-near-limit). Pinned by
            # stacks/tests/test_ui_stack_fi_memory.py.
            memory_size=1024,
        )
        # A failed refresh is retried by the next scheduled run, an hour
        # later. Lambda's default of two async retries would triple Athena load
        # during exactly the queue congestion that caused the failure.
        fleet_intelligence_fn.configure_async_invoke(retry_attempts=0)
        # Hourly, at minute 50 (issue 2026-10-08-fi-lifecycle-refresh-athena-load).
        # Every 10 minutes it was 95% of the account's Athena queries and 2.2 TB of
        # scans a day, for cost data that changes monthly and tire data daily.
        # A cron fixes the minute (a rate() starts whenever the rule was created):
        # Athena's shared queue is busiest at the start of the hour and half past
        # (2026-10-08: p95 241 s, max 908 s in :00-:10; max 0 s in :50-:59). An
        # hour is also far above the 900 s timeout, so runs can no longer overlap.
        # The refresh alarms below, lifecycle_cache.MAX_AGE_SECONDS and index.
        # _UNAVAILABLE_MESSAGE follow this schedule; change them together
        # (stacks/tests/test_ui_stack_fi_refresh_cadence.py).
        fleet_lifecycle_cache_rule = events.Rule(
            self, "FleetLifecycleCacheRefreshRule",
            description=(
                "Rebuilds the cached Athena inputs behind "
                "GET /api/v1/fleet-intelligence/lifecycle"
            ),
            schedule=events.Schedule.cron(minute="50"),
        )
        fleet_lifecycle_cache_rule.add_target(events_targets.LambdaFunction(
            fleet_intelligence_fn,
            event=events.RuleTargetInput.from_object(
                {"fleetIntelligenceTask": "refresh-lifecycle-cache"}
            ),
            retry_attempts=0,
        ))

        # ── Refresh health alarms (issue 2026-10-06-fi-refresh-has-no-alarm) ──
        # The refresh above is the only writer of the views the Lifecycle and cost
        # pages read. The views are served for 6 hours after the last success, so
        # a failing refresh is invisible until every page answers 503. Each run
        # prints one EMF record (services/fleet_intelligence/index.py
        # `_emit_refresh_metrics`): succeeded 1/0, failed 1/0, scopes not computed,
        # seconds. Namespace, names and the Stage dimension are pinned on both
        # sides by deployment/stacks/tests/test_ui_stack_fi_refresh_alarms.py.
        #
        # Thresholds, for an hourly schedule whose runs take 1-15 minutes. Every
        # period spans at least one run, so none is empty while the schedule runs
        # (an empty period would flap an alarm to OK, or falsely to stale):
        # - failing: 2 failed runs in 3 hours (2 of about 3). One failed run is
        #   usually a congested Athena queue and the next run recovers; two in a
        #   row is a pattern (4 of 12 failed on 2026-10-06 before the cache fix).
        # - scopes not computed: any in 2 hours. That scope's page answers 500
        #   until the data is fixed, and the next run repeats it, so it is never
        #   transient.
        # - views going stale: no successful run in 2 hours 30 minutes, on
        #   FILL(m, 0). 2.5 h, not 2: around one failed run the two successes are
        #   2 hours plus a few minutes apart (start jitter, run length, metric
        #   ingestion), so a 2-hour window would briefly see only the failure and
        #   page ALARM then OK for a single failed run (review cycle 2, S1). So a
        #   Lambda killed at its timeout or a disabled schedule (no record at all)
        #   alarms too. A plain metric would not: CloudWatch reads an evaluation
        #   range wider than the alarm's window and, when it finds any real
        #   datapoint there (the last success), ignores the missing-data setting,
        #   so the alarm could fire only after the pages already answer 503
        #   (docs: "Configuring how CloudWatch alarms treat missing data"; AVX's
        #   run-staleness alarms in vsa-tier2-stack.ts do the same). FILL makes
        #   every window a datapoint, 0 when empty. That leaves about 3 h 15 min
        #   before the pages answer 503 (6 hours after the last good run started).
        fi_metrics_namespace = "CMS/FleetIntelligence"

        def _fi_refresh_metric(name: str, period: Duration) -> cloudwatch.Metric:
            return cloudwatch.Metric(
                namespace=fi_metrics_namespace,
                metric_name=name,
                dimensions_map={"Stage": fi_stage},
                statistic="Sum",
                period=period,
            )

        fi_log_hint = (
            f" Logs: /aws/lambda/{fleet_intelligence_fn.function_name} — search "
            "'lifecycle cache refresh failed' and 'adp_source: chunk' (which Athena "
            "query failed, by exception type)."
        )
        fi_refresh_alarms = [
            cloudwatch.Alarm(
                self, "FiLifecycleRefreshFailingAlarm",
                alarm_name=f"{construct_id}-fi-lifecycle-refresh-failing",
                alarm_description=(
                    "Fleet Intelligence: 2 or more of the hourly view refreshes failed in "
                    "3 hours. Pages keep serving the last views for up to 6 hours, "
                    "then answer 503." + fi_log_hint
                ),
                metric=_fi_refresh_metric("LifecycleRefreshFailed", Duration.hours(3)),
                threshold=2,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
                ),
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ),
            cloudwatch.Alarm(
                self, "FiLifecycleScopesNotComputedAlarm",
                alarm_name=f"{construct_id}-fi-lifecycle-scopes-not-computed",
                alarm_description=(
                    "Fleet Intelligence: the refresh could not compute one or more "
                    "scopes or cost groupings; requests for them answer 500. Logs: "
                    f"/aws/lambda/{fleet_intelligence_fn.function_name} — search "
                    "'not computed' (scope and exception type)."
                ),
                metric=_fi_refresh_metric("LifecycleScopesNotComputed", Duration.hours(2)),
                threshold=1,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
                ),
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ),
            cloudwatch.Alarm(
                self, "FiLifecycleViewsStaleAlarm",
                alarm_name=f"{construct_id}-fi-lifecycle-views-stale",
                alarm_description=(
                    "Fleet Intelligence: no successful view refresh in 2.5 hours (two "
                    "hourly runs in a row failing, timing out, or not running). The "
                    "Lifecycle and cost pages answer 503 6 hours after the last good run "
                    "started." + fi_log_hint
                ),
                metric=cloudwatch.MathExpression(
                    expression="FILL(m, 0)",
                    using_metrics={
                        # CDK writes the expression's period below onto this metric;
                        # change that one (this one is only kept equal to it).
                        "m": _fi_refresh_metric("LifecycleRefreshSucceeded", Duration.minutes(150)),
                    },
                    period=Duration.minutes(150),
                    label="Successful refreshes (missing = 0)",
                ),
                threshold=1,
                comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
            ),
        ]
        for fi_alarm in fi_refresh_alarms:
            fi_alarm.add_alarm_action(cw_actions.SnsAction(security_operators_topic))
            fi_alarm.add_ok_action(cw_actions.SnsAction(security_operators_topic))

        # ── Dashboard aggregates refresher ─────────────────────────────────────
        # Runs every 15 minutes (user decision 2026-10-07; read cost at fleet
        # scale); scans the five core tables and writes per-scope summaries
        # into the metrics cache table.  The read side's MAX_AGE_S (90 min,
        # six runs) and the alarm windows (45 min, three runs) follow this
        # schedule; change all three together.  EMF namespace:
        # CMS/DashboardAggregates, dimension Stage, metrics RefreshSucceeded,
        # RefreshFailed, ScopesNotComputed, RefreshSeconds.
        def _da_arn(table_name: str) -> str:
            return Stack.of(self).format_arn(
                service="dynamodb", resource="table", resource_name=table_name
            )

        dashboard_aggregates_role = iam.Role(
            self, "DashboardAggregatesRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name(
                "service-role/AWSLambdaBasicExecutionRole")],
        )
        dashboard_aggregates_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:Scan"],
            resources=[
                _da_arn(table_names[k])
                for k in ("vehicles", "fleets", "safety_events",
                          "maintenance_events")
            ],
        ))
        # Trips are read by a Query per vehicle on the thin totals index only, never
        # a Scan of the table (spec 2026-12-19-cost-defects-f1-f2, F1: the Scan read
        # ~350M units a week). No Scan grant on trips, so the old path can't return.
        dashboard_aggregates_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:Query"],
            resources=[f"{_da_arn(table_names['trips'])}/index/{TRIPS_TOTALS_INDEX}"],
        ))
        dashboard_aggregates_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"],
            resources=[_da_arn(table_names["dashboard_metrics_cache"])],
            conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": [
                "dashboard_metrics_manifest", "dashboard_metrics#*",
            ]}},
        ))
        dashboard_aggregates_fn = lambda_.Function(
            self, "DashboardAggregatesFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="dashboard_aggregates.refresh_handler",
            code=lambda_.Code.from_asset(
                "../modules/cms_ui/source/handlers/main_api", follow_symlinks=SymlinkFollowMode.ALWAYS),
            role=dashboard_aggregates_role,
            # Below the 15-minute schedule so a slow run ends before the next
            # starts: two overlapping runs could publish an older generation over
            # a newer one (review cycle 1, area A S2).
            timeout=Duration.seconds(840),
            memory_size=1024,
            environment={
                "VEHICLES_TABLE_NAME": table_names["vehicles"],
                "FLEETS_TABLE_NAME": table_names["fleets"],
                "TRIPS_TABLE_NAME": table_names["trips"],
                "TRIPS_TOTALS_INDEX_NAME": TRIPS_TOTALS_INDEX,
                "SAFETY_EVENTS_TABLE_NAME": table_names["safety_events"],
                "MAINTENANCE_ALERTS_TABLE_NAME": table_names["maintenance_events"],
                "DASHBOARD_METRICS_CACHE_TABLE": table_names["dashboard_metrics_cache"],
                "DEPLOYMENT_STAGE": fi_stage,
            },
        )
        dashboard_aggregates_fn.configure_async_invoke(retry_attempts=0)
        dashboard_aggregates_rule = events.Rule(
            self, "DashboardAggregatesRefreshRule",
            schedule=events.Schedule.rate(Duration.minutes(15)),
        )
        dashboard_aggregates_rule.add_target(events_targets.LambdaFunction(
            dashboard_aggregates_fn, retry_attempts=0))
        _da_ns = "CMS/DashboardAggregates"
        _da_log = f"/aws/lambda/{dashboard_aggregates_fn.function_name}"
        _da_hint = (
            " The dashboard and trip count answer 503 90 minutes after the last success."
            f" Logs: {_da_log}.")

        def _da_metric(name: str, period) -> cloudwatch.Metric:
            return cloudwatch.Metric(
                namespace=_da_ns, metric_name=name,
                dimensions_map={"Stage": fi_stage}, statistic="Sum", period=period,
            )

        da_alarms = [
            cloudwatch.Alarm(self, "DashboardAggregatesRefreshFailingAlarm",
                alarm_name=f"{construct_id}-dashboard-aggregates-refresh-failing",
                alarm_description=(
                    "Dashboard aggregates: 2+ refreshes failed in 45 minutes (3 runs)."
                    + _da_hint),
                metric=_da_metric("RefreshFailed", Duration.minutes(45)),
                threshold=2,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD),
                evaluation_periods=1, datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING),
            cloudwatch.Alarm(self, "DashboardAggregatesScopesNotComputedAlarm",
                alarm_name=f"{construct_id}-dashboard-aggregates-scopes-not-computed",
                alarm_description=(
                    "Dashboard aggregates: a scope was not computed in 45 minutes (3 runs)."
                    + _da_hint),
                metric=_da_metric("ScopesNotComputed", Duration.minutes(45)),
                threshold=1,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD),
                evaluation_periods=1, datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING),
            cloudwatch.Alarm(self, "DashboardAggregatesStaleAlarm",
                alarm_name=f"{construct_id}-dashboard-aggregates-stale",
                alarm_description=(
                    "Dashboard aggregates: no successful refresh in 45 minutes (3 runs), 45 minutes before the pages go dark."
                    + _da_hint),
                metric=_da_metric("RefreshSucceeded", Duration.minutes(45)),
                threshold=1,
                comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
                evaluation_periods=1, datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.BREACHING),
        ]
        for da_alarm in da_alarms:
            da_alarm.add_alarm_action(cw_actions.SnsAction(security_operators_topic))
            da_alarm.add_ok_action(cw_actions.SnsAction(security_operators_topic))

        # ── Command Center (spec 2026-12-11-command-center § D3, § D4, § D11) ──
        # One asset, two functions. The refresher runs every registry provider every
        # 5 minutes and publishes one snapshot generation into the metrics cache table
        # under the command_center* partition keys; the API reads that snapshot (no Scan).
        # Bundling refuses stale `_shared/` reader copies (tools/copy_readers.py --check).
        check_command_center_readers()
        command_center_thresholds_json()  # validates the document; synth fails on a bad one
        check_command_center_bundled_thresholds()  # the Lambdas read the bundled copy
        cc_leading_keys = {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": [
            "command_center_manifest", "command_center#*",
        ]}}
        cc_cache_arn = _da_arn(table_names["dashboard_metrics_cache"])
        cc_fi_cache = f"arn:aws:s3:::{fi_results_bucket}/{fi_cache_prefix}_cache/"
        cc_code = lambda_.Code.from_asset(
            "../services/command_center",
            exclude=["tests", "tools", "**/__pycache__", "*.pyc", ".pytest_cache",
                     ".ruff_cache", ".mypy_cache", "*.md"],
        )

        cc_refresh_role = iam.Role(
            self, "CommandCenterRefreshRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name(
                "service-role/AWSLambdaBasicExecutionRole")],
        )
        cc_refresh_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:Scan"],
            resources=[
                _da_arn(table_names["vehicles"]),
                _da_arn(f"cms-{_main_api_stage}-critical-events"),
                _da_arn(f"cms-{_main_api_stage}-vehicle-campaign-status"),
                _da_arn(table_names["campaigns"]),
            ],
        ))
        cc_refresh_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:BatchGetItem"],
            resources=[cc_cache_arn],
            conditions=cc_leading_keys,
        ))
        # OTA tile (Group 5, T5.1): the SDV OTA v1a tables are owned by OtaStack, which deploys
        # after this stack, so they are named here, never imported. Exact table and index ARNs;
        # each read names only the attributes services/command_center/providers/ota.py projects
        # (a read without a projection, or naming any other attribute, is refused by IAM).
        from stacks import ota_stack as _ota_names  # noqa: PLC0415 - naming only, no construct
        cc_ota_campaigns = _ota_names.campaigns_table_name(_main_api_stage)
        cc_ota_status = _ota_names.vehicle_status_table_name(_main_api_stage)

        def _cc_projected(attrs: tuple[str, ...]) -> dict:
            return {
                "ForAllValues:StringEquals": {"dynamodb:Attributes": list(attrs)},
                "Null": {"dynamodb:Attributes": "false"},
                "StringEqualsIfExists": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"},
            }

        cc_refresh_role.add_to_policy(iam.PolicyStatement(
            sid="CommandCenterOtaCampaignIndex",
            actions=["dynamodb:Query"],
            resources=[f"{_da_arn(cc_ota_campaigns)}/index/{_ota_names.CAMPAIGN_STATUS_INDEX}"],
            conditions=_cc_projected(("campaignId", "status")),
        ))
        cc_refresh_role.add_to_policy(iam.PolicyStatement(
            sid="CommandCenterOtaCampaignRows",
            actions=["dynamodb:BatchGetItem"],
            resources=[_da_arn(cc_ota_campaigns)],
            conditions=_cc_projected(("campaignId", "status", "haltHistory", "thresholds", "silRun")),
        ))
        cc_refresh_role.add_to_policy(iam.PolicyStatement(
            sid="CommandCenterOtaVehicleStatus",
            actions=["dynamodb:Query"],
            resources=[f"{_da_arn(cc_ota_status)}/index/campaignId-index"],
            conditions=_cc_projected(("vin", "campaignId", "state", "wave", "updatedAtMs")),
        ))
        # Exactly the FI cache objects the quality/recall/warranty providers read. The
        # results bucket is SSE-S3 (the FI role has no KMS statement for it), so no
        # kms:Decrypt is needed here.
        cc_refresh_role.add_to_policy(iam.PolicyStatement(
            actions=["s3:GetObject"],
            resources=[
                f"{cc_fi_cache}quality-signals-v1.json",
                f"{cc_fi_cache}fi-recall-views-v1/*",
                f"{cc_fi_cache}fi-warranty-views-v1/*",
            ],
        ))
        cc_refresh_fn = lambda_.Function(
            self, "CommandCenterRefreshFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="refresh.handler",
            code=cc_code,
            role=cc_refresh_role,
            timeout=Duration.seconds(240),
            memory_size=1024,
            # Exactly the keys services/command_center reads. The OTA stall window and
            # fallback thresholds are the status job's own (ota_stack.STATUS_TUNING).
            environment={
                "VEHICLES_TABLE_NAME": table_names["vehicles"],
                "CRITICAL_EVENTS_TABLE_NAME": f"cms-{_main_api_stage}-critical-events",
                "VEHICLE_CAMPAIGN_STATUS_TABLE":
                    f"cms-{_main_api_stage}-vehicle-campaign-status",
                "CAMPAIGNS_TABLE_NAME": table_names["campaigns"],
                "DASHBOARD_METRICS_CACHE_TABLE": table_names["dashboard_metrics_cache"],
                "ADP_REGION": fi_athena_region,
                "ATHENA_OUTPUT_LOC": fi_cache_location,
                "DEPLOYMENT_STAGE": fi_stage,
                "OTA_CAMPAIGNS_TABLE": cc_ota_campaigns,
                "OTA_VEHICLE_STATUS_TABLE": cc_ota_status,
                "OTA_STALL_MS": _ota_names.STATUS_TUNING["ota.status.stall.ms"],
                "OTA_DEFAULT_MAX_FAILURE_RATE": _ota_names.STATUS_TUNING["ota.status.failure.rate"],
                "OTA_DEFAULT_MIN_TERMINAL": _ota_names.STATUS_TUNING["ota.status.min.terminal"],
            },
        )
        cc_refresh_fn.configure_async_invoke(retry_attempts=0)
        cc_refresh_rule = events.Rule(
            self, "CommandCenterRefreshRule",
            schedule=events.Schedule.rate(Duration.minutes(5)),
        )
        cc_refresh_rule.add_target(events_targets.LambdaFunction(
            cc_refresh_fn, retry_attempts=0))

        cc_api_role = iam.Role(
            self, "CommandCenterApiRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name(
                "service-role/AWSLambdaBasicExecutionRole")],
        )
        cc_api_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:BatchGetItem"],
            resources=[cc_cache_arn],
            conditions=cc_leading_keys,
        ))
        cc_api_fn = lambda_.Function(
            self, "CommandCenterApiFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="api.handler",
            code=cc_code,
            role=cc_api_role,
            timeout=Duration.seconds(10),
            memory_size=512,
            environment={
                "DASHBOARD_METRICS_CACHE_TABLE": table_names["dashboard_metrics_cache"],
                "DEPLOYMENT_STAGE": fi_stage,
                # The population scope honours the maker groups only on CS portal ID tokens (prompt 302).
                "CS_PORTAL_CLIENT_ID": self.cs_portal_backend_client_id,
            },
        )

        _cc_ns = "CMS/CommandCenter"
        _cc_hint = (
            f" Logs: /aws/lambda/{cc_refresh_fn.function_name},"
            f" /aws/lambda/{cc_api_fn.function_name}.")

        def _cc_metric(name: str, statistic: str, period) -> cloudwatch.Metric:
            return cloudwatch.Metric(
                namespace=_cc_ns, metric_name=name,
                dimensions_map={"Stage": fi_stage}, statistic=statistic, period=period,
            )

        cc_alarms = [
            # The refresher emits SnapshotAge 0 at publish, so staleness is "no
            # successful run published": ProviderSucceeded is emitted once per
            # completed run (any count, even 0), and a run that fails before publish
            # emits nothing. SampleCount < 1 in 30 minutes = six missed runs.
            cloudwatch.Alarm(self, "CommandCenterSnapshotStaleAlarm",
                alarm_name=f"{construct_id}-command-center-snapshot-stale",
                alarm_description=(
                    "Command Center: no snapshot published in 30 minutes (6 runs)."
                    + _cc_hint),
                metric=_cc_metric("ProviderSucceeded", "SampleCount", Duration.minutes(30)),
                threshold=1,
                comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
                evaluation_periods=1, datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.BREACHING),
            cloudwatch.Alarm(self, "CommandCenterProviderFailingAlarm",
                alarm_name=f"{construct_id}-command-center-provider-failing",
                alarm_description=(
                    "Command Center: a tile provider failed three runs in a row"
                    " (ProviderFailedTile by Tile names which)." + _cc_hint),
                metric=_cc_metric("ProviderFailed", "Sum", Duration.minutes(5)),
                threshold=1,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD),
                evaluation_periods=3, datapoints_to_alarm=3,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING),
            cloudwatch.Alarm(self, "CommandCenterRefreshSlowAlarm",
                alarm_name=f"{construct_id}-command-center-refresh-slow",
                alarm_description=(
                    "Command Center: a refresh took over 60 s (timeout 240 s)." + _cc_hint),
                metric=cc_refresh_fn.metric_duration(
                    statistic="Maximum", period=Duration.minutes(5)),
                threshold=60_000,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
                evaluation_periods=1, datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING),
            # The spec names API Gateway p95. Method-level API Gateway metrics are not
            # enabled on this stage, so the alarm is the API Lambda's p95 duration and
            # the live check measures end-to-end latency instead.
            cloudwatch.Alarm(self, "CommandCenterApiLatencyAlarm",
                alarm_name=f"{construct_id}-command-center-api-latency",
                alarm_description=(
                    "Command Center: API Lambda p95 duration over 600 ms in 15 minutes."
                    + _cc_hint),
                metric=cc_api_fn.metric_duration(statistic="p95", period=Duration.minutes(15)),
                threshold=600,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
                evaluation_periods=1, datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING),
        ]
        for cc_alarm in cc_alarms:
            cc_alarm.add_alarm_action(cw_actions.SnsAction(security_operators_topic))
            cc_alarm.add_ok_action(cw_actions.SnsAction(security_operators_topic))

        # § D3 (spec 2026-09-25-cms-fi-adp-wide-lifecycle): hourly rule that
        # triggers the ADP-wide lifecycle rollup computation and writes the
        # pre-computed artifact read by GET /lifecycle as the population block.
        # A failed run is retried by the next scheduled run (1 hour later);
        # no immediate retry to avoid queuing up multiple expensive Athena
        # queries during a congestion spike.
        fleet_adp_rollup_rule = events.Rule(
            self, "FleetAdpRollupRefreshRule",
            description=(
                "Refreshes the pre-computed ADP lifecycle rollup artifact "
                "returned as the population block of GET /api/v1/fleet-intelligence/lifecycle"
            ),
            schedule=events.Schedule.rate(Duration.hours(1)),
        )
        fleet_adp_rollup_rule.add_target(events_targets.LambdaFunction(
            fleet_intelligence_fn,
            event=events.RuleTargetInput.from_object(
                {"fleetIntelligenceTask": "refresh-adp-rollup"}
            ),
            retry_attempts=0,
        ))
        # Spec 2026-10-27 D4 / T1.2b: ADP rollup refresh alarms.
        # Hourly schedule → 2 failures in 3 h (≈ 3 runs). Stale: FILL(m, 0) with
        # missing-data breaching — fires before the artifact expires at 26 h
        # (ADP_ROLLUP_MAX_AGE_SECONDS), giving ~23 h of notice before GET /lifecycle
        # returns a 503 for the population block.
        fi_adp_rollup_alarms = [
            cloudwatch.Alarm(
                self, "FiAdpRollupRefreshFailingAlarm",
                alarm_name=f"{construct_id}-fi-adp-rollup-refresh-failing",
                alarm_description=(
                    "Fleet Intelligence: 2 or more ADP rollup refreshes failed "
                    "in 3 hours. The GET /lifecycle population block serves the "
                    "last artifact for up to 26 hours (ADP_ROLLUP_MAX_AGE_SECONDS), "
                    "then answers 503."
                ),
                metric=_fi_refresh_metric("AdpRollupRefreshFailed", Duration.hours(3)),
                threshold=2,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
                ),
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ),
            cloudwatch.Alarm(
                self, "FiAdpRollupViewsStaleAlarm",
                alarm_name=f"{construct_id}-fi-adp-rollup-views-stale",
                alarm_description=(
                    "Fleet Intelligence: no successful ADP rollup refresh in 3 hours "
                    "(failing, timing out or not running). The artifact stays usable "
                    "for up to 26 hours (ADP_ROLLUP_MAX_AGE_SECONDS)." + fi_log_hint
                ),
                metric=cloudwatch.MathExpression(
                    expression="FILL(m, 0)",
                    using_metrics={"m": _fi_refresh_metric("AdpRollupRefreshSucceeded", Duration.hours(3))},
                    period=Duration.hours(3),
                ),
                threshold=1,
                comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
            ),
        ]
        for fi_alarm in fi_adp_rollup_alarms:
            fi_alarm.add_alarm_action(cw_actions.SnsAction(security_operators_topic))
            fi_alarm.add_ok_action(cw_actions.SnsAction(security_operators_topic))
        # Spec 2026-10-05-fi-recall-warranty-stage-c § G6-1: hourly rule that
        # reads ADP recall views and DMS warranty data, publishes the recall and
        # warranty view caches independently so a failing DMS read does not
        # block the recall cache (§ G6-11).
        fleet_recall_cache_rule = events.Rule(
            self, "FleetRecallCacheRefreshRule",
            description=(
                "Rebuilds the cached recall and warranty views behind "
                "GET /api/v1/fleet-intelligence/recalls* and /warranty*"
            ),
            schedule=events.Schedule.rate(Duration.hours(1)),
        )
        fleet_recall_cache_rule.add_target(events_targets.LambdaFunction(
            fleet_intelligence_fn,
            event=events.RuleTargetInput.from_object(
                {"fleetIntelligenceTask": "refresh-recall-cache"}
            ),
            retry_attempts=0,
        ))
        # Recall / warranty refresh alarms — same SNS action as the lifecycle alarm.
        # Hourly schedule → threshold of 2 failures in 3 hours (≈ 3 runs).
        fi_recall_alarms = [
            cloudwatch.Alarm(
                self, "FiRecallRefreshFailingAlarm",
                alarm_name=f"{construct_id}-fi-recall-refresh-failing",
                alarm_description=(
                    "Fleet Intelligence: 2 or more recall cache refreshes failed "
                    "in 3 hours. Recall and return-to-service pages serve stale "
                    "data for up to 26 hours, then answer 503."
                ),
                metric=_fi_refresh_metric("RecallRefreshFailed", Duration.hours(3)),
                threshold=2,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
                ),
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ),
            cloudwatch.Alarm(
                self, "FiWarrantyRefreshFailingAlarm",
                alarm_name=f"{construct_id}-fi-warranty-refresh-failing",
                alarm_description=(
                    "Fleet Intelligence: 2 or more warranty cache refreshes failed "
                    "in 3 hours. Warranty pages serve stale data for up to 26 hours, "
                    "then answer 503."
                ),
                metric=_fi_refresh_metric("WarrantyRefreshFailed", Duration.hours(3)),
                threshold=2,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
                ),
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ),
            # SDV OTA D-223a (review p223 cycle 1): the recall campaign index is written
            # after a successful recall publish; a failing build or put is otherwise seen
            # only when OTA campaign creates with a recall link start being refused once
            # the stored index is older than 26 hours. Same shape as the recall alarm.
            cloudwatch.Alarm(
                self, "FiRecallIndexFailingAlarm",
                alarm_name=f"{construct_id}-fi-recall-index-failing",
                alarm_description=(
                    "Fleet Intelligence: the recall campaign index failed to build or "
                    "write 2 or more times in 3 hours while the recall views published. "
                    "OTA campaign creates that link a recall are refused once the stored "
                    "index is 26 hours old. Logs: /aws/lambda/"
                    f"{fleet_intelligence_fn.function_name} — search "
                    "'recall campaign index not written'."
                ),
                metric=_fi_refresh_metric("RecallIndexFailed", Duration.hours(3)),
                threshold=2,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
                ),
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ),
        ]
        # Staleness (backlog row "Recall cache staleness alarm"): the two failing alarms
        # above treat missing data as not breaching, so a refresh that times out or a
        # schedule that stops writes no record and pages nobody while the Recalls and
        # Warranty pages serve an ever older cache. These alarm when no refresh of that
        # cache succeeded in 2.5 hours (two hourly runs in a row failing, timing out or
        # not running), on FILL(m, 0) with missing data breaching, as the lifecycle stale
        # alarm does; a single failed run between two successes can't trip them. The
        # pages answer 503 26 hours after the last good refresh
        # (recall_source.RECALL_MAX_AGE_SECONDS), so this fires about 23 hours earlier.
        for _cache, _metric, _pages in (
            ("recall", "RecallRefreshSucceeded", "Recall and return-to-service pages"),
            ("warranty", "WarrantyRefreshSucceeded", "Warranty pages"),
        ):
            fi_recall_alarms.append(cloudwatch.Alarm(
                self, f"Fi{_cache.capitalize()}CacheStaleAlarm",
                alarm_name=f"{construct_id}-fi-{_cache}-cache-stale",
                alarm_description=(
                    f"Fleet Intelligence: no successful {_cache} cache refresh in 2.5 hours "
                    "(two hourly runs in a row failing, timing out, or not running). "
                    f"{_pages} keep serving the last cache and answer 503 26 hours after "
                    f"the last good refresh. Logs: /aws/lambda/{fleet_intelligence_fn.function_name}"
                    f" — search '{_cache} cache refresh failed' or 'Task timed out'."
                ),
                metric=cloudwatch.MathExpression(
                    expression="FILL(m, 0)",
                    using_metrics={
                        # CDK writes the expression's period below onto this metric;
                        # change that one (this one is only kept equal to it).
                        "m": _fi_refresh_metric(_metric, Duration.minutes(150)),
                    },
                    period=Duration.minutes(150),
                    label=f"Successful {_cache} refreshes (missing = 0)",
                ),
                threshold=1,
                comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
            ))
        for fi_alarm in fi_recall_alarms:
            fi_alarm.add_alarm_action(cw_actions.SnsAction(security_operators_topic))
            fi_alarm.add_ok_action(cw_actions.SnsAction(security_operators_topic))

        # Spec 2026-10-05-fi-fleet-health-stage-d D4 (task 7.3): hourly fleet-health
        # views (faults, PM status, Agent 2 findings). Return to service after a fault
        # grounding reads them, so they refresh hourly. Minute 47 keeps the Athena reads
        # off :00-:14 and :28-:34, where the other FI refreshes queue.
        fleet_health_cache_rule = events.Rule(
            self, "FleetHealthCacheRefreshRule",
            description=(
                "Rebuilds the cached fleet-health views behind "
                "GET /api/v1/fleet-intelligence/faults*, /health-findings and /pm/compliance"
            ),
            schedule=events.Schedule.cron(minute="47"),
        )
        fleet_health_cache_rule.add_target(events_targets.LambdaFunction(
            fleet_intelligence_fn,
            event=events.RuleTargetInput.from_object(
                {"fleetIntelligenceTask": "refresh-health-cache"}
            ),
            retry_attempts=0,
        ))
        # Each run (hourly, up to 15 minutes) prints one EMF record: HealthRefreshSucceeded
        # 1 only when all three view groups published. Failing: 2 failed runs in 3 hours
        # (>= one interval plus the timeout). Stale: no success in 3 hours, built on
        # FILL(m, 0) because a plain metric with missing-data breaching ignores the gap
        # once any datapoint is in the evaluated range; 3 h >= 2 runs + the timeout, so one
        # failed run between two successes doesn't page, and 3 h + 1 h is well inside the
        # 26 h the routes serve a view for.
        fi_health_alarms = [
            cloudwatch.Alarm(
                self, "FiHealthRefreshFailingAlarm",
                alarm_name=f"{construct_id}-fi-health-refresh-failing",
                alarm_description=(
                    "Fleet Intelligence: 2 or more fleet-health view refreshes failed in "
                    "3 hours. The Service, PM Compliance and return-to-service checks "
                    "serve the last views for up to 26 hours, then say unavailable "
                    "(return to service after a fault grounding is refused)."
                ),
                metric=_fi_refresh_metric("HealthRefreshFailed", Duration.hours(3)),
                threshold=2,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
                ),
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ),
            cloudwatch.Alarm(
                self, "FiHealthViewsStaleAlarm",
                alarm_name=f"{construct_id}-fi-health-views-stale",
                alarm_description=(
                    "Fleet Intelligence: no complete fleet-health view refresh in 3 hours "
                    "(failing, partial, timing out or not running)." + fi_log_hint
                ),
                metric=cloudwatch.MathExpression(
                    expression="FILL(m, 0)",
                    using_metrics={"m": _fi_refresh_metric("HealthRefreshSucceeded", Duration.hours(3))},
                    period=Duration.hours(3),
                ),
                threshold=1,
                comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
            ),
        ]
        for fi_alarm in fi_health_alarms:
            fi_alarm.add_alarm_action(cw_actions.SnsAction(security_operators_topic))
            fi_alarm.add_ok_action(cw_actions.SnsAction(security_operators_topic))

        # ── Population cache refresh rule (G8-D6, task 8.2) ───────────────────
        # Minute 52 keeps this off :00-:14 (lifecycle), :28-:34 (lifecycle 10-min
        # sub-interval) and away from :47 (health). retry_attempts=0: a failed
        # refresh waits for the next hourly run.
        population_cache_rule = events.Rule(
            self, "PopulationCacheRefreshRule",
            description=(
                "Rebuilds the hourly population caches behind "
                "GET /api/v1/fleet-intelligence/population/*"
            ),
            schedule=events.Schedule.cron(minute="52"),
        )
        population_cache_rule.add_target(events_targets.LambdaFunction(
            fleet_intelligence_fn,
            event=events.RuleTargetInput.from_object(
                {"fleetIntelligenceTask": "refresh-population-cache"}
            ),
            retry_attempts=0,
        ))
        fi_population_alarms = [
            cloudwatch.Alarm(
                self, "FiPopulationRefreshFailingAlarm",
                alarm_name=f"{construct_id}-fi-population-refresh-failing",
                alarm_description=(
                    "Fleet Intelligence: 2 or more population cache refreshes failed "
                    "in 3 hours. Population pages serve stale data for up to 26 hours, "
                    "then answer 503."
                ),
                metric=_fi_refresh_metric("PopulationRefreshFailed", Duration.hours(3)),
                threshold=2,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
                ),
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ),
            cloudwatch.Alarm(
                self, "FiPopulationViewsStaleAlarm",
                alarm_name=f"{construct_id}-fi-population-views-stale",
                alarm_description=(
                    "Fleet Intelligence: no complete population cache refresh in 3 hours "
                    "(failing, partial, timing out or not running)." + fi_log_hint
                ),
                metric=cloudwatch.MathExpression(
                    expression="FILL(m, 0)",
                    using_metrics={"m": _fi_refresh_metric("PopulationRefreshSucceeded", Duration.hours(3))},
                    period=Duration.hours(3),
                ),
                threshold=1,
                comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
            ),
        ]
        for fi_alarm in fi_population_alarms:
            fi_alarm.add_alarm_action(cw_actions.SnsAction(security_operators_topic))
            fi_alarm.add_ok_action(cw_actions.SnsAction(security_operators_topic))

        # ── Rebalancing cache refresh rule (G7E-D2, G7E-D8, task 7.2) ─────────
        # Daily at 06:40 UTC: after the AVX agent's 06:00 run (which reads the same
        # ADP inputs) and away from the lifecycle refresh at minute 50, the recall
        # refresh at :00 (hourly), and the health/population refreshes at :47/:52.
        # retry_attempts=0: a failed day waits for tomorrow's scheduled run.
        fleet_rebalance_cache_rule = events.Rule(
            self, "FleetRebalanceCacheRefreshRule",
            description=(
                "Rebuilds the daily rebalancing views behind "
                "GET /api/v1/fleet-intelligence/rebalancing-views/*"
            ),
            schedule=events.Schedule.cron(minute="40", hour="6"),
        )
        fleet_rebalance_cache_rule.add_target(events_targets.LambdaFunction(
            fleet_intelligence_fn,
            event=events.RuleTargetInput.from_object(
                {"fleetIntelligenceTask": "refresh-rebalance-cache"}
            ),
            retry_attempts=0,
        ))
        # Daily schedule → threshold of 1 failure per day (the only run).
        # Stale alarm: FILL(m, 0) because a plain metric with missing-data breaching
        # ignores the gap once any datapoint is in the evaluated range.  A 30-hour
        # window is wider than 26 h (REBALANCE_MAX_AGE_SECONDS) so the stale alarm
        # fires before the routes serve "unavailable".  Same reasoning as the health
        # and population refresh alarms above.
        fi_rebalance_alarms = [
            cloudwatch.Alarm(
                self, "FiRebalanceRefreshFailingAlarm",
                alarm_name=f"{construct_id}-fi-rebalance-refresh-failing",
                alarm_description=(
                    "Fleet Intelligence: the rebalancing cache refresh failed. "
                    "Rebalancing pages serve stale data for up to 26 hours, "
                    "then answer unavailable."
                ),
                metric=_fi_refresh_metric("RebalanceRefreshFailed", Duration.hours(30)),
                threshold=1,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
                ),
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ),
            cloudwatch.Alarm(
                self, "FiRebalanceViewsStaleAlarm",
                alarm_name=f"{construct_id}-fi-rebalance-views-stale",
                alarm_description=(
                    "Fleet Intelligence: no complete rebalancing view refresh in 30 hours "
                    "(failing, partial, timing out or not running)." + fi_log_hint
                ),
                metric=cloudwatch.MathExpression(
                    expression="FILL(m, 0)",
                    using_metrics={"m": _fi_refresh_metric("RebalanceRefreshSucceeded", Duration.hours(30))},
                    period=Duration.hours(30),
                ),
                threshold=1,
                comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
            ),
        ]
        for fi_alarm in fi_rebalance_alarms:
            fi_alarm.add_alarm_action(cw_actions.SnsAction(security_operators_topic))
            fi_alarm.add_ok_action(cw_actions.SnsAction(security_operators_topic))

        # ── Sim-operator return-to-service rule (spec 2026-11-02-fi-ground-book-return D5) ──
        # Minute 55 keeps this after the :47 health refresh (which builds the health
        # view the gate reads) and the :52 population refresh, and outside the
        # busy Athena windows (:00-:14, :28-:34). retry_attempts=0: a failed run
        # waits for the next hourly tick; the returned rows leave the open-groundings
        # index so no cursor is needed.
        sim_operator_return_rule = events.Rule(
            self, "SimOperatorReturnRule",
            description=(
                "Hourly: return eligible FI-fault-grounded vehicles to service "
                "(simulated fleet operator stand-in, spec 2026-11-02 D5). "
                "No-op for fleets with simOperatorReturnToService not True."
            ),
            schedule=events.Schedule.cron(minute="55"),
        )
        sim_operator_return_rule.add_target(events_targets.LambdaFunction(
            fleet_intelligence_fn,
            event=events.RuleTargetInput.from_object(
                {"fleetIntelligenceTask": "sim-operator-return"}
            ),
            retry_attempts=0,
        ))
        # Alarm: any error in a run fires immediately (SimOperatorErrors > 0).
        # Period 3600 s (1 h) matches the hourly schedule; missing data is
        # NOT_BREACHING (no errors when the job doesn't run, or runs on fleets all
        # with the setting off, is not an alarm state).
        # IAM note: FiFleetsGetItem (FleetIntelligenceRebalancePolicy) already grants
        # dynamodb:GetItem on the fleets table for rebalancing; the sim-operator job's
        # per-fleet GetItem is covered by the same statement — no new statement needed.
        sim_operator_alarm = cloudwatch.Alarm(
            self, "SimOperatorErrorsAlarm",
            alarm_name=f"{construct_id}-sim-operator-errors",
            alarm_description=(
                "Fleet Intelligence: simulated fleet operator return-to-service job "
                "reported errors in the last hour. One or more vehicles could not be "
                f"returned to service. Logs: "
                f"/aws/lambda/{fleet_intelligence_fn.function_name}."
            ),
            metric=_fi_refresh_metric("SimOperatorErrors", Duration.hours(1)),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        sim_operator_alarm.add_alarm_action(cw_actions.SnsAction(security_operators_topic))
        sim_operator_alarm.add_ok_action(cw_actions.SnsAction(security_operators_topic))

        # D10g: stale alarm — no completed run in 3 hours (hourly job failing, timing out,
        # or not running). Same FILL(m, 0) / BREACHING shape as FiLifecycleViewsStaleAlarm.
        sim_operator_stale_alarm = cloudwatch.Alarm(
            self, "SimOperatorStaleAlarm",
            alarm_name=f"{construct_id}-sim-operator-stale",
            alarm_description=(
                "no completed return-to-service run in 3 hours "
                "(the hourly job failing, timing out or not running)"
            ),
            metric=cloudwatch.MathExpression(
                expression="FILL(m, 0)",
                using_metrics={
                    "m": _fi_refresh_metric("SimOperatorRunCompleted", Duration.hours(3)),
                },
                period=Duration.hours(3),
            ),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
        )
        sim_operator_stale_alarm.add_alarm_action(cw_actions.SnsAction(security_operators_topic))
        sim_operator_stale_alarm.add_ok_action(cw_actions.SnsAction(security_operators_topic))

        # One API-scoped Lambda permission for every CMSAPI method, not one per method. The
        # function's resource policy is capped at 20,480 bytes and each per-method statement is
        # ~480 bytes; the FI routes reached 52 statements (~25 KB, stage E G7) and the deploy would
        # fail on AddPermission. The per-method statements also duplicated the explicit
        # APIGatewayInvokeFleetIntelligence grant below (CMSAPI/*/*/*). AVX spec group8-notes G8-F2;
        # test_ui_stack_fi_lambda_policy_budget.py holds the budget. The explicit grant now
        # duplicates the API-scoped one; it stays because it's already deployed under a fixed
        # logical ID and doesn't depend on how CDK names integration permissions.
        fleet_intelligence_integration = apigateway.LambdaIntegration(
            fleet_intelligence_fn, scope_permission_to_method=False
        )
        fleet_intelligence_fn.add_permission(
            "APIGatewayInvokeFleetIntelligence",
            principal=iam.ServicePrincipal("apigateway.amazonaws.com"),
            source_arn=self.api.arn_for_execute_api(),
        )

        def _fi_method(res, http):
            res.add_method(
                http, fleet_intelligence_integration,
                authorizer=cognito_authorizer,
                authorization_type=apigateway.AuthorizationType.COGNITO,
            )

        # Command Center (spec 2026-12-11-command-center § D4). An explicit resource,
        # so /api/v1/{proxy+} does not take it.
        v1_resource.add_resource("command-center").add_method(
            "GET", apigateway.LambdaIntegration(cc_api_fn),
            authorizer=cognito_authorizer,
            authorization_type=apigateway.AuthorizationType.COGNITO,
        )

        fi_root = v1_resource.add_resource("fleet-intelligence")
        fi_cpm = fi_root.add_resource("cpm")
        _fi_method(fi_cpm, "GET")
        _fi_method(fi_cpm.add_resource("outliers"), "GET")
        fi_lifecycle = fi_root.add_resource("lifecycle")
        # NEW 2026-09-14 (spec 2026-09-14-cms-fleet-lifecycle-view Fix Group 1):
        # wire the GET method to the bare /lifecycle node so the fleet-scoped
        # route is reachable. Without this line the resource existed but had
        # no methods, so authenticated requests returned 404 from API Gateway
        # and never reached the Lambda's _handle_fleet_lifecycle dispatch.
        _fi_method(fi_lifecycle, "GET")
        _fi_method(fi_lifecycle.add_resource("{vehicleId}"), "GET")
        fi_pm = fi_root.add_resource("pm")
        fi_pm_schedules = fi_pm.add_resource("schedules")
        _fi_method(fi_pm_schedules, "GET")
        _fi_method(fi_pm_schedules, "POST")
        _fi_method(fi_pm.add_resource("compliance"), "GET")
        fi_pm_schedule_id = fi_pm_schedules.add_resource("{id}")
        _fi_method(fi_pm_schedule_id.add_resource("complete"), "POST")
        # Spec 2026-10-05-fi-fleet-health-stage-d D6 (task 7.1/7.3): PM plans replace the
        # per-vehicle schedules. The two schedule POSTs above stay routed to the FI Lambda,
        # which answers 410 for every caller (group7-notes G7-D6), so a removed method can't
        # fall through to the hand-made /api/v1/{proxy+} and reach main_api instead.
        fi_pm_plans = fi_pm.add_resource("plans")
        _fi_method(fi_pm_plans, "GET")
        _fi_method(fi_pm_plans, "POST")
        fi_pm_plan_id = fi_pm_plans.add_resource("{planId}")
        _fi_method(fi_pm_plan_id, "PUT")
        _fi_method(fi_pm_plan_id.add_resource("complete"), "POST")

        # Spec 2026-10-02-fi-cost-stage-b § G6-D6: cost and cost-actions routes.
        _fi_method(fi_root.add_resource("cost"), "GET")
        fi_cost_actions = fi_root.add_resource("cost-actions")
        _fi_method(fi_cost_actions, "GET")
        _fi_method(fi_cost_actions, "POST")
        # Spec 2026-10-27-fi-energy-tab D4: the Energy tab on Cost per mile.
        _fi_method(fi_root.add_resource("energy"), "GET")

        # Spec 2026-10-05-fi-recall-warranty-stage-c § G6-5: 8 recall/warranty/
        # grounding routes.
        fi_recalls = fi_root.add_resource("recalls")
        _fi_method(fi_recalls, "GET")
        fi_recall_campaign = fi_recalls.add_resource("{campaignId}")
        _fi_method(fi_recall_campaign.add_resource("vehicles"), "GET")
        fi_vin_root = fi_root.add_resource("vehicles")
        fi_vin = fi_vin_root.add_resource("{vin}")
        _fi_method(fi_vin.add_resource("recalls"), "GET")
        _fi_method(fi_vin.add_resource("coverage"), "GET")
        fi_warranty = fi_root.add_resource("warranty")
        _fi_method(fi_warranty.add_resource("summary"), "GET")
        _fi_method(fi_warranty.add_resource("claims"), "GET")
        fi_groundings = fi_root.add_resource("groundings")
        _fi_method(fi_groundings, "POST")
        fi_grounding_vehicle = fi_groundings.add_resource("{vehicleId}")
        _fi_method(fi_grounding_vehicle.add_resource("return-to-service"), "POST")
        # AVX spec 2026-11-02-fi-ground-book-return D8 (Group 9): operator override.
        fi_grounding_override = fi_grounding_vehicle.add_resource("return-to-service-override")
        _fi_method(fi_grounding_override, "POST")
        # Spec D9b: retry route to cancel unused bookings after an override return.
        _fi_method(fi_grounding_vehicle.add_resource("override-bookings"), "POST")

        # Spec 2026-10-05-fi-fleet-health-stage-d D4, D7 (task 7.1/7.3): fleet faults and
        # Agent 2's health findings, served from the hourly health views.
        fi_faults = fi_root.add_resource("faults")
        _fi_method(fi_faults, "GET")
        _fi_method(fi_faults.add_resource("summary"), "GET")
        _fi_method(fi_vin.add_resource("faults"), "GET")
        _fi_method(fi_root.add_resource("health-findings"), "GET")

        # ── Population / maker-track routes (G8-D1, spec D § 8.1/8.2) ─────────
        # All under /api/v1/fleet-intelligence/population/.
        # Read routes: product-engineer, connected-services (G8-D3).
        # Write routes: product-engineer only (AVX enforces group on the received token).
        fi_pop = fi_root.add_resource("population")
        fi_pop_patterns = fi_pop.add_resource("patterns")
        _fi_method(fi_pop_patterns, "GET")
        fi_pop_pattern_id = fi_pop_patterns.add_resource("{patternId}")
        _fi_method(fi_pop_pattern_id, "GET")
        _fi_method(fi_pop_pattern_id.add_resource("investigations"), "POST")
        _fi_method(fi_pop.add_resource("signals"), "GET")
        _fi_method(fi_pop.add_resource("health-rollup"), "GET")
        _fi_pop_threads = fi_pop.add_resource("threads")
        _fi_method(_fi_pop_threads, "GET")
        _fi_pop_thread_id = _fi_pop_threads.add_resource("{threadId}")
        _fi_method(_fi_pop_thread_id, "GET")
        _fi_method(_fi_pop_thread_id.add_resource("issue"), "POST")
        fi_pop_campaigns = fi_pop.add_resource("campaigns")
        _fi_method(fi_pop_campaigns.add_resource("software"), "GET")
        # G8 task 8.1: vehicle record and list (one add_resource per assignment —
        # test_authorization.py's AST parser cannot follow chained assignments).
        fi_pop_vehicles = fi_pop.add_resource("vehicles")
        _fi_method(fi_pop_vehicles, "GET")
        fi_pop_vehicles_vin = fi_pop_vehicles.add_resource("{vin}")
        _fi_method(fi_pop_vehicles_vin, "GET")
        # One add_resource per assignment: test_authorization.py's route catalog parses
        # this file and can't follow a chained `.add_resource(...).add_resource(...)`.
        fi_pop_investigations = fi_pop.add_resource("investigations")
        _fi_pop_inv = fi_pop_investigations.add_resource("{investigationId}")
        _fi_method(_fi_pop_inv, "GET")
        _fi_method(_fi_pop_inv.add_resource("decision"), "POST")
        _fi_method(_fi_pop_inv.add_resource("decline"), "POST")

        # Spec 2026-10-06-fi-rebalancing-stage-e G7E-D8 (task 7.2): rebalancing routes.
        # Direct children of fi_root (no "rebalancing/" segment — the handler dispatches
        # on event["resource"] which equals the un-prefixed path; G7E-D13).
        # One add_resource per assignment: test_authorization.py's route scanner
        # cannot follow chained .add_resource(...).add_resource(...).
        fi_rebal_locations = fi_root.add_resource("locations")
        _fi_method(fi_rebal_locations, "GET")
        fi_rebal_utilization = fi_root.add_resource("utilization")
        _fi_method(fi_rebal_utilization, "GET")
        fi_rebal_demand = fi_root.add_resource("demand")
        _fi_method(fi_rebal_demand, "GET")
        fi_rebal_gaps = fi_root.add_resource("gaps")
        _fi_method(fi_rebal_gaps, "GET")
        fi_rebal_moves = fi_root.add_resource("moves")
        _fi_method(fi_rebal_moves, "GET")
        _fi_method(fi_rebal_moves, "POST")

        # ── Rule-approved moves: the internal API (stage E Group 8, U6) ───────────────
        # AVX spec group8-notes G8-D1/D2. Its own REST API, not a method on CMSAPI:
        # with a resource policy attached, API Gateway requires an explicit Allow in it
        # for every Cognito-authorized method, so a policy on CMSAPI would gate every
        # route on the public surface (and the hand-made /api/v1/{proxy+}). Within one
        # account an IAM-authorized call passes on EITHER the identity or the resource
        # policy, so only an explicit Deny limits the route to one role; and with no
        # Allow here the AVX role also needs its own execute-api grant (AVX ships it
        # behind its live flag), so neither side alone opens the route.
        # https://docs.aws.amazon.com/apigateway/latest/developerguide/apigateway-authorization-flow.html
        self.fi_internal_api = apigateway.RestApi(
            self, "FiInternalApi",
            rest_api_name=f"{construct_id}-fi-internal-api",
            description=(
                "CMS FI internal API: rule-approved moves from the AVX auto-approver, "
                "sim-operator groundings from the AVX sim-operator and maker diagnostic "
                "reads from the AVX Tier 2 job (IAM only)"
            ),
            endpoint_types=[apigateway.EndpointType.REGIONAL],
            policy=iam.PolicyDocument(statements=[
                iam.PolicyStatement(
                    sid="DenyEveryoneButTheAvxInternalCallers",
                    effect=iam.Effect.DENY,
                    principals=[iam.AnyPrincipal()],
                    actions=["execute-api:Invoke"],
                    resources=["execute-api:/*"],
                    conditions={
                        "StringNotEquals": {
                            "aws:PrincipalArn": [
                                fi_avx_auto_approver_role_arn,
                                fi_avx_sim_operator_role_arn,
                                fi_avx_tier2_role_arn,
                            ],
                        },
                    },
                ),
            ]),
            deploy_options=apigateway.StageOptions(
                throttling_rate_limit=5, throttling_burst_limit=10,
            ),
        )
        # One add_resource per assignment (test_authorization.py's scanner).
        fi_int_api = self.fi_internal_api.root.add_resource("api")
        fi_int_v1 = fi_int_api.add_resource("v1")
        fi_int_fi = fi_int_v1.add_resource("fleet-intelligence")
        fi_int_internal = fi_int_fi.add_resource("internal")
        fi_int_moves = fi_int_internal.add_resource("moves")
        # Its own integration, scoped to this one method: the CMSAPI integration above grants
        # API-wide, and this API's Lambda permission must name only the move route.
        fi_internal_integration = apigateway.LambdaIntegration(
            fleet_intelligence_fn, allow_test_invoke=False
        )
        fi_int_moves.add_method(
            "POST", fi_internal_integration,
            authorization_type=apigateway.AuthorizationType.IAM,
        )
        # Spec 2026-11-02-fi-ground-book-return D10f: sim-operator groundings route.
        # One add_resource per assignment (test_authorization.py's scanner).
        fi_int_groundings = fi_int_internal.add_resource("groundings")
        fi_int_groundings.add_method(
            "POST", fi_internal_integration,
            authorization_type=apigateway.AuthorizationType.IAM,
        )
        # Spec 2026-11-10-quality-agent-sovd-reads D1: maker diagnostic reads (AVX Tier 2).
        # One add_resource per assignment (test_authorization.py's scanner).
        fi_int_diag_reads = fi_int_internal.add_resource("diagnostic-reads")
        fi_int_diag_reads.add_method(
            "POST", fi_internal_integration,
            authorization_type=apigateway.AuthorizationType.IAM,
        )
        fi_int_diag_results = fi_int_diag_reads.add_resource("results")
        fi_int_diag_results.add_method(
            "POST", fi_internal_integration,
            authorization_type=apigateway.AuthorizationType.IAM,
        )
        CfnOutput(
            self, "FiInternalApiEndpoint",
            value=self.fi_internal_api.url,
            description=(
                "CMS FI internal API base URL; AVX reads it from "
                f"/cvx/{fi_stage}/cms-fi-internal-api-endpoint (stage E task 8.4)"
            ),
        )

        # /api/v1/{proxy+} created manually via API Gateway API (not managed by CDK)
        # to avoid Lambda policy size limit. Covered by existing prod/*/* permission.

        # Root-level proxy for any other endpoints
        proxy_resource = self.api.root.add_resource("{proxy+}")
        proxy_resource.add_method("ANY", fleet_integration, authorizer=cognito_authorizer, authorization_type=apigateway.AuthorizationType.COGNITO)
        
        # ── WebSocket API for real-time fleet telemetry ──────────────────
        ws_handler = lambda_.Function(
            self, "WSHandler",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="websocket_handler.handler",
            code=lambda_.Code.from_asset("../services/websocket/lambda"),
            environment={
                'WS_CONNECTIONS_TABLE': ws_connections_table_name,
            },
            timeout=Duration.seconds(30),
            memory_size=256,
        )
        
        self.ws_api = apigatewayv2.CfnApi(
            self, "CMSWebSocketAPI",
            name=f"{construct_id}-ws",
            protocol_type="WEBSOCKET",
            route_selection_expression="$request.body.action",
        )
        
        ws_integration = apigatewayv2.CfnIntegration(
            self, "WSIntegration",
            api_id=self.ws_api.ref,
            integration_type="AWS_PROXY",
            integration_uri=f"arn:aws:apigateway:{self.region}:lambda:path/2015-03-31/functions/{ws_handler.function_arn}/invocations",
        )
        
        # ── Lambda authorizer for WebSocket $connect ──────────────────────────
        # Default: $connect requires a Cognito JWT passed as ?token=<jwt>.
        # Opt-in (cms.allow_unauth_websocket=true): all routes anonymous — demo only.
        allow_unauth_ws = self.node.try_get_context(
            "cms.allow_unauth_websocket"
        ) in (True, "true", "1")

        ws_authorizer = None
        if not allow_unauth_ws:
            from stacks._ws_authorizer_bundle import bundle_ws_authorizer
            ws_authorizer_handler = lambda_.Function(
                self, "WSAuthorizerHandler",
                runtime=lambda_.Runtime.PYTHON_3_12,
                architecture=lambda_.Architecture.X86_64,
                handler="ws_authorizer.handler",
                # Bundle PyJWT[crypto] + cryptography (linux x86_64 wheels) WITH the
                # source. Plain from_asset would omit the deps → the authorizer would
                # ModuleNotFoundError at cold start and reject every $connect. No
                # Docker; see stacks/_ws_authorizer_bundle.py.
                code=lambda_.Code.from_asset(bundle_ws_authorizer()),
                environment={
                    "USER_POOL_ID": self.user_pool.user_pool_id,
                    "USER_POOL_CLIENT_ID": self.user_pool_client.user_pool_client_id,
                    # AWS_REGION is injected automatically by the Lambda runtime.
                },
                timeout=Duration.seconds(10),
                memory_size=256,
            )
            ws_authorizer = apigatewayv2.CfnAuthorizer(
                self, "WSAuthorizer",
                api_id=self.ws_api.ref,
                name=f"{construct_id}-ws-authorizer",
                authorizer_type="REQUEST",
                authorizer_uri=(
                    f"arn:aws:apigateway:{self.region}:lambda:path/"
                    f"2015-03-31/functions/{ws_authorizer_handler.function_arn}/invocations"
                ),
                identity_source=["route.request.querystring.token"],
            )
            ws_authorizer_handler.add_permission(
                "WSAuthorizerInvokePermission",
                principal=iam.ServicePrincipal("apigateway.amazonaws.com"),
                source_arn=(
                    f"arn:aws:execute-api:{self.region}:{self.account}:"
                    f"{self.ws_api.ref}/authorizers/*"
                ),
            )

        for route_key in ["$connect", "$disconnect", "$default"]:
            safe_name = route_key.replace("$", "")
            route_kwargs: dict = {
                "api_id": self.ws_api.ref,
                "route_key": route_key,
                "target": f"integrations/{ws_integration.ref}",
            }
            # $connect carries the authorizer; $disconnect and $default run on
            # already-authenticated connections per the AWS WebSocket API design.
            if route_key == "$connect" and ws_authorizer is not None:
                route_kwargs["authorization_type"] = "CUSTOM"
                route_kwargs["authorizer_id"] = ws_authorizer.ref
            apigatewayv2.CfnRoute(self, f"WSRoute{safe_name}", **route_kwargs)
        
        apigatewayv2.CfnStage(
            self, "WSStage",
            api_id=self.ws_api.ref,
            stage_name="live",
            auto_deploy=True,
        )
        
        ws_handler.add_permission(
            "WSInvokePermission",
            principal=iam.ServicePrincipal("apigateway.amazonaws.com"),
            source_arn=f"arn:aws:execute-api:{self.region}:{self.account}:{self.ws_api.ref}/*",
        )
        
        ws_handler.add_to_role_policy(
            iam.PolicyStatement(
                actions=["execute-api:ManageConnections"],
                resources=[f"arn:aws:execute-api:{self.region}:{self.account}:{self.ws_api.ref}/live/*"],
            )
        )

        # WS connections table grants. The handler:
        #   $connect    → PutItem  (registers connectionId + fleetId)
        #   $disconnect → DeleteItem
        #   $default    → GetItem  (looks up the caller's fleet)
        # Plus Query on the fleetId-index GSI so ws-fanout can list a fleet's
        # active connections. The table lives in storage_stack; we build the
        # ARN from the same name-string both stacks share (line 187 here,
        # line 394 in storage_stack.py) instead of taking a cross-stack
        # construct dependency. Was missing entirely — caused HTTP 502 on
        # every $connect (issue 2026-05-28-cms-staging-ws-502-iam-gap).
        ws_handler.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "dynamodb:PutItem",
                    "dynamodb:DeleteItem",
                    "dynamodb:GetItem",
                    "dynamodb:Query",
                ],
                resources=[
                    f"arn:aws:dynamodb:{self.region}:{self.account}:table/{ws_connections_table_name}",
                    f"arn:aws:dynamodb:{self.region}:{self.account}:table/{ws_connections_table_name}/index/*",
                ],
            )
        )

        ws_endpoint = f"wss://{self.ws_api.ref}.execute-api.{self.region}.amazonaws.com/live"
        CfnOutput(self, "WebSocketEndpoint", value=ws_endpoint, export_name=f"{construct_id}-ws-endpoint")
        _pk_stage, _pk_contract, _pk_values = self._platform_key_values
        write_platform_keys(self.platform_keys_stack, _pk_stage, "ui", {**_pk_values, "ws/url": ws_endpoint},
                            contract=_pk_contract)
        
        # Resolve sibling stack outputs at synth time so the runtime config is
        # populated even when env vars aren't exported. Priority:
        #   1. Explicit env var (lets users override without redeploying siblings)
        #   2. Synth-time CloudFormation describe-stacks lookup
        #   3. Empty string (downstream code handles missing endpoints)
        #
        # runtimeConfig endpoint-race hardening (issue
        # 2026-06-15-runtimeconfig-endpoint-race-hardening): when sibling
        # stacks don't yet exist at UI-synth time, the lookup falls back to
        # "" silently and ships an unusable runtimeConfig.json to S3.
        # _resolve_endpoint now tracks every empty fallback in
        # unresolved_endpoints and emits a stderr warning so the operator can
        # see the gap during `cdk synth` / `cdk deploy`. The list is also
        # baked into runtimeConfig.json under `_unresolved_endpoints` for
        # post-deploy inspection (a smoke test in tests/e2e/test_clean_deploy.py
        # asserts no key in this list corresponds to a stack that IS deployed).
        stage = os.environ.get('DEPLOYMENT_STAGE', 'dev')
        region = self.region
        unresolved_endpoints: list = []

        def _resolve_endpoint(
            env_var: str,
            stack_suffix: str,
            output_keys: list,
            config_key: str,
        ) -> str:
            """Resolve a sibling-stack endpoint at synth time.

            Returns "" and records ``config_key`` in ``unresolved_endpoints``
            (with a stderr warning) when neither the env var nor any
            ``describe-stacks`` lookup yields a value. ``config_key`` is the
            runtimeConfig.json field name, which is what makes the warning
            and the post-deploy provenance useful.
            """
            val = os.environ.get(env_var, "").strip()
            if val:
                return val
            stack_name = f"cms-{stage}-{stack_suffix}"
            for key in output_keys:
                v = _lookup_stack_output(stack_name, key, region)
                if v:
                    return v
            unresolved_endpoints.append(config_key)
            print(
                f"⚠️  [runtimeConfig] {config_key} unresolved at synth time "
                f"(env={env_var} unset; cms-{stage}-{stack_suffix} "
                f"outputs {output_keys} not reachable). "
                f"Empty value will ship to S3 unless `make regenerate-runtime-config` "
                f"runs after the sibling stack deploys.",
                file=sys.stderr,
                flush=True,
            )
            return ""

        # data-processing endpoint has a third source: an explicit
        # constructor arg from app.py that wins over both env var and
        # describe-stacks lookup. Track that for provenance too.
        if self._data_processing_api_endpoint:
            data_processing_endpoint = self._data_processing_api_endpoint
        else:
            data_processing_endpoint = _resolve_endpoint(
                "DATA_PROCESSING_API_ENDPOINT",
                "data-processing",
                ["APIEndpoint"],
                "dataProcessingApiEndpoint",
            )
        simulation_endpoint = _resolve_endpoint(
            "SIMULATION_API_ENDPOINT",
            "simulation",
            ["SimulationApiUrl"],
            "simulationApiEndpoint",
        )
        commands_endpoint = _resolve_endpoint(
            "COMMANDS_API_ENDPOINT",
            "commands",
            ["CommandsApiUrl"],
            "commandsApiEndpoint",
        )

        # Cognito domain: prefer env var, else look up what's attached to this
        # stack's user pool (only resolvable on re-deploys, not first deploy).
        cognito_domain = os.environ.get("COGNITO_DOMAIN", "").strip()
        if not cognito_domain:
            existing_pool_id = _lookup_stack_output(f"cms-{stage}-ui", "UserPoolId", region)
            if existing_pool_id:
                cognito_domain = _lookup_cognito_domain(existing_pool_id, region)
        if not cognito_domain:
            # cognito_domain is optional (Federate is opt-in), but flag it for
            # provenance so operators know whether the empty value is by
            # design (no Federate) or a misconfiguration (env var missing).
            unresolved_endpoints.append("cognitoDomain")
            print(
                "⚠️  [runtimeConfig] cognitoDomain unresolved at synth time "
                "(env=COGNITO_DOMAIN unset; user pool has no Hosted UI domain). "
                "Federate / Hosted UI login will be unavailable until COGNITO_DOMAIN "
                "is set or a domain is attached to the user pool.",
                file=sys.stderr,
                flush=True,
            )

        # Bedrock-agents sibling stack — retired 2026-09-06 per spec
        # `2026-09-05-cms-vfo-teardown`. Context key kept read-only for
        # back-compat; value is ignored, no Fn.ImportValue is emitted.
        bedrock_agents_stack_name = ""
        _ = self.node.try_get_context("bedrockAgentsStackName")  # accepted, ignored

        # Create dynamic runtime config after API is created
        runtime_config = {
            "awsRegion": self.region,
            "mapAuth": {
                "identityPoolClient": f"cognito-idp.{self.region}.amazonaws.com/{self.user_pool.user_pool_id}",
                "mapName": self.map.ref,
                "identityPoolId": self.identity_pool.ref
            },
            "locationServices": {
                "mapName": self.map.ref,
                "placeIndexName": self.place_index.ref, 
                "routeCalculatorName": self.route_calculator_name,
                "region": self.region,
                "enabled": True
            },
            "isDemoMode": "false",
            # 2026-09-02: showDemoButtons + demoPasswords emission removed. The
            # last consumers (Quick-login buttons on the login page, auto-sign-in
            # useEffect in SimpleAuthProvider, persona-switch dropdown in the
            # top-nav account menu) were deleted in commits 2ca6f6f7, 1349ef78,
            # and the current change. See
            # issues/2026-09-02-cms-persona-dropdown-removed/ for context.
            "apiEndpoint": self.api.url,
            "wsEndpoint": ws_endpoint,
            "userPreferencesApiEndpoint": self.api.url,
            "awsCredentials": {
                "region": self.region,
                "identityPoolId": self.identity_pool.ref,
                "userPoolId": self.user_pool.user_pool_id,
                "userPoolWebClientId": self.user_pool_client.user_pool_client_id
            },
            "dataProcessingApiEndpoint": data_processing_endpoint,
            "simulationApiEndpoint": simulation_endpoint,
            "commandsApiEndpoint": commands_endpoint,
            "cognitoDomain": cognito_domain,
            # The provider sign-in button (stacks/cms_ui_sign_in.py). identityProvider is left out when unset, so
            # the Hosted UI shows its own choice; scripts/build_runtime_config.py writes both the same way.
            "signInLabel": self._ui_sign_in_label,
            **({"identityProvider": self._ui_identity_provider} if self._ui_identity_provider else {}),
            # Bedrock agents block — retired 2026-09-06 per spec
            # `2026-09-05-cms-vfo-teardown`. Kept as empty strings/dict for
            # one-release back-compat with any external consumer that reads
            # runtimeConfig.json directly. The web chat routes to CVX's
            # `/assistant/chat` endpoint via `vsaApiEndpoint`; the fleet-view
            # surface is served by `services/fleet_intelligence/` (Tier 1).
            # Whole block is safe to delete in a follow-on release once no
            # reader remains.
            "bedrockAgent": {
                "agentId": "",
                "agentAliasId": "",
                "region": self.region,
                "agents": _build_bedrock_agents_dict(self, bedrock_agents_stack_name),
            },
            # Provenance metadata for runtimeConfig endpoint-race hardening
            # (issue 2026-06-15-runtimeconfig-endpoint-race-hardening).
            #
            # `_resolved_at`: ISO-8601 UTC timestamp captured at synth time.
            # `regenerate-runtime-config` overwrites this object in S3, so a
            # post-deploy refresh will surface a newer timestamp than the
            # original synth-baked value. Useful for distinguishing "ran the
            # regenerate target" vs "still on the original synth-time bake".
            #
            # `_unresolved_endpoints`: list of runtimeConfig field names that
            # fell back to "" at synth time because the corresponding sibling
            # stack didn't exist or didn't have the expected output. The
            # post-deploy smoke test in tests/e2e/test_clean_deploy.py asserts
            # that no key in this list corresponds to a stack that IS
            # currently deployed (i.e. unresolved == legitimately absent).
            "_resolved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "_unresolved_endpoints": list(unresolved_endpoints),
        }

        # ── DMS console URL (spec 2026-08-31-dms-standalone-ui T4.2) ─────────
        #
        # Consumed ONLY by the frontend's `DealerPersonaBanner`, which nudges a
        # dealer-persona user toward the standalone DMS app. Opt-in per stage:
        #
        #   -c dmsUiUrl=https://<dms-console-host>
        #
        # Absent by default, and the banner degrades to link-free text when it is
        # absent, so an unset key yields a correct page rather than a dead link.
        #
        # NOT a reinstatement of `dmsApiEndpoint`, which T4.4 removed: CMS no
        # longer calls the DMS API. This is a human-navigable URL only.
        #
        # Deliberately NOT hardcoded. The first implementation baked a specific
        # external hostname (of the form `<name>.awsi.aws.dev`) into the bundle;
        # that host does not exist (the `awsi.aws.dev` parent zone is not ours)
        # and `awsi.aws.dev` is an internal hostname, so `make ui-quick-deploy`'s
        # pre-sync secret scan correctly refused to ship the build.
        _dms_ui_url = (self.node.try_get_context("dmsUiUrl") or "").strip()
        if _dms_ui_url:
            if not _dms_ui_url.startswith("https://"):
                raise ValueError(
                    f"dmsUiUrl must be an https:// URL (got {_dms_ui_url!r})"
                )
            runtime_config["dmsUiUrl"] = _dms_ui_url

        # Deploy frontend assets from the built React app
        frontend_deployment = s3deploy.BucketDeployment(
            self, "FrontendDeployment",
            sources=[
                s3deploy.Source.asset(
                    "../modules/cms_ui/source/frontend/build",
                    exclude=list(FRONTEND_ASSET_EXCLUDE),
                ),
                s3deploy.Source.json_data("runtimeConfig.json", runtime_config)
            ],
            destination_bucket=self.frontend_bucket,
            distribution=self.distribution,
            distribution_paths=["/*"],
            memory_limit=512,
            ephemeral_storage_size=Size.mebibytes(1024)
        )
        
        # Create default user with custom resource
        default_user_email = "FleetManager@example.com"
        # The demo user's password is generated by Secrets Manager and never placed
        # in the CloudFormation template.  CMS_DEMO_DEFAULT_PASSWORD is no longer
        # read here — see issues/2026-08-04-prod-demo-credential-plaintext-in-cfn-template
        # for the three exposure sites this replaces and the prior history of the defect.

        # --- Secrets Manager secret (generated server-side; value never in template) ---
        # Precedent: deployment/stacks/eval_user_stack.py:44-56
        # password_length=24 with require_each_included_type satisfies the pool
        # policy at ui_stack.py:266-272 (min 8, lower, upper, digits, symbols).
        # exclude_characters strips shell-hazardous chars so the value is safe to
        # pass through a shell for the staging demo-button path.
        demo_password_secret = secretsmanager.Secret(
            self,
            "DemoUserPassword",
            secret_name=f"cms-{stage}-demo-user-password",
            description="Auto-generated demo user password; never appears in the CloudFormation template.",
            generate_secret_string=secretsmanager.SecretStringGenerator(
                password_length=24,
                require_each_included_type=True,
                exclude_characters=" $\"'\\`",
            ),
        )

        # --- IAM role for the demo-password setter Lambda ---
        # AWSLambdaBasicExecutionRole covers CloudWatch Logs.
        # Two additional statements, least-privilege scoped to exact ARNs:
        demo_password_setter_role = iam.Role(
            self,
            "DemoPasswordSetterRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AWSLambdaBasicExecutionRole")
            ],
        )
        demo_password_setter_role.add_to_policy(
            iam.PolicyStatement(
                actions=["secretsmanager:GetSecretValue"],
                resources=[demo_password_secret.secret_arn],
            )
        )
        demo_password_setter_role.add_to_policy(
            iam.PolicyStatement(
                actions=["cognito-idp:AdminSetUserPassword"],
                resources=[self.user_pool.user_pool_arn],
            )
        )

        # --- Explicit log group with bounded retention ---
        # RetentionDays.ONE_WEEK bounds the blast radius if a future edit
        # accidentally logs sensitive data, and ensures the group is not left at
        # the CloudWatch never-expire default.
        demo_password_setter_logs = logs.LogGroup(
            self,
            "DemoPasswordSetterLogs",
            log_group_name=f"/aws/lambda/cms-{stage}-demo-password-setter",
            retention=logs.RetentionDays.ONE_WEEK,
        )

        # --- Inline Lambda: fetches secret, calls adminSetUserPassword ---
        # Code.from_inline → ZipFile property → cfnresponse is available.
        # Handler contract (each point test-asserted by test_demo_credential_guard.py):
        #   - Never logs the secret value or any derivative.
        #   - Returns no Data (prevents Fn::GetAtt leakage).
        #   - Responds on every path, including exceptions.
        #   - Scrubs exception text before passing to cfnresponse reason=.
        #   - Delete is a no-op success.
        # Precedent: deployment/stacks/telemetry_integration_stack.py:64-93
        demo_password_setter_fn = lambda_.Function(
            self,
            "DemoPasswordSetterFn",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="index.handler",
            role=demo_password_setter_role,
            timeout=Duration.minutes(2),
            log_group=demo_password_setter_logs,
            code=lambda_.Code.from_inline(
                """
import boto3
import cfnresponse
import logging

logger = logging.getLogger()
logger.setLevel(logging.INFO)

def handler(event, context):
    request_type = event.get('RequestType', '')
    props = event.get('ResourceProperties', {})
    secret_arn = props.get('SecretArn', '')
    user_pool_id = props.get('UserPoolId', '')
    username = props.get('Username', '')
    version_id = props.get('SecretVersionId', '')

    # Delete is a no-op: the Cognito user is removed with the pool.
    if request_type == 'Delete':
        cfnresponse.send(event, context, cfnresponse.SUCCESS, {})
        return

    logger.info(
        'DemoPasswordSetter: RequestType=%s SecretVersionId=%s',
        request_type, version_id,
    )
    try:
        sm = boto3.client('secretsmanager')
        secret_value = sm.get_secret_value(SecretId=secret_arn)['SecretString']

        cognito = boto3.client('cognito-idp')
        cognito.admin_set_user_password(
            UserPoolId=user_pool_id,
            Username=username,
            Password=secret_value,
            Permanent=True,
        )
        logger.info('DemoPasswordSetter: password set successfully')
        # Return no Data — nothing must be retrievable via Fn::GetAtt.
        cfnresponse.send(event, context, cfnresponse.SUCCESS, {})
    except Exception as exc:
        # Scrub the exception text before surfacing it in CloudFormation
        # events.  botocore InvalidPasswordException can echo policy detail;
        # a naive str(exc) in this path is the most likely accidental-
        # disclosure route in the whole design.
        exc_type = type(exc).__name__
        safe_reason = f'DemoPasswordSetter failed: {exc_type} (details redacted)'
        logger.error('DemoPasswordSetter error: %s', exc_type)
        cfnresponse.send(event, context, cfnresponse.FAILED, {}, reason=safe_reason)
"""
            ),
        )

        # --- Custom resource: drives adminSetUserPassword via the Lambda ---
        # SecretVersionId is resolved at synth time so that a rotation (which
        # increments the AWSCURRENT version) produces a property diff → CloudFormation
        # sends an Update event → handler re-applies the new value.  Degrades to ""
        # on first deploy (secret not yet created) or when synth runs without
        # credentials (spurious-but-idempotent re-apply — documented trade-off in
        # spec § Design and decisions.md).
        secret_version_id = _lookup_secret_version_id(
            f"cms-{stage}-demo-user-password", self.region
        )

        set_demo_user_password = CustomResource(
            self,
            "SetDemoUserPassword",
            service_token=demo_password_setter_fn.function_arn,
            resource_type="Custom::CmsDemoUserPassword",
            properties={
                "SecretArn": demo_password_secret.secret_arn,
                "UserPoolId": self.user_pool.user_pool_id,
                "Username": default_user_email,
                "SecretVersionId": secret_version_id,
            },
        )

        default_user_resource = custom_resource.AwsCustomResource(
            self, "DefaultUserResource",
            on_create=custom_resource.AwsSdkCall(
                service="CognitoIdentityServiceProvider",
                action="adminCreateUser",
                parameters={
                    "UserPoolId": self.user_pool.user_pool_id,
                    "Username": default_user_email,
                    "MessageAction": "SUPPRESS",
                    # TemporaryPassword intentionally omitted: Cognito generates one
                    # internally and it is never used because the custom resource
                    # (SetDemoUserPassword) sets the permanent password immediately.
                    "UserAttributes": [
                        {"Name": "email", "Value": default_user_email},
                        {"Name": "email_verified", "Value": "true"}
                    ]
                },
                physical_resource_id=custom_resource.PhysicalResourceId.of("default-user-create")
            ),
            policy=custom_resource.AwsCustomResourcePolicy.from_statements([
                iam.PolicyStatement(
                    actions=[
                        "cognito-idp:AdminCreateUser",
                    ],
                    resources=[self.user_pool.user_pool_arn]
                )
            ])
        )

        # Dependency order: DefaultUserResource → secret → SetDemoUserPassword
        # (the secret already depends on nothing at synth; set_demo_user_password
        # must wait for the user to exist before it can set the password).
        set_demo_user_password.node.add_dependency(default_user_resource)
        set_demo_user_password.node.add_dependency(demo_password_secret)

        # Add default user to fleet-operator group.
        #
        # De-privilege 2026-08-07 (spec 2026-08-05-cms-demo-identity-model, Group A2):
        #   FleetManager@example.com no longer holds platform-admin.  fleet-operator is
        #   the minimum group that enables fleet read+write (including OEM1 enroll/unenroll
        #   per admin_bulk_enroll/handler.py:329) without cross-fleet admin, fleet-create,
        #   or user-management surfaces.  Admin demo surfaces are reserved for a separately-
        #   named account not targeted by any convenience affordance.
        #
        # COORDINATION with deprivilege_demo_personas.py:
        #   This on_create fires only when CDK creates the resource (new deployments or
        #   resource replacement).  For the live staging pool, the script
        #   deployment/scripts/deprivilege_demo_personas.py --stage staging --apply
        #   performs the actual platform-admin removal + fleet-operator addition on the
        #   existing account.  CDK and the script converge to the same target state.
        add_to_admin_group_resource = custom_resource.AwsCustomResource(
            self, "DefaultUserAdminGroupResource",
            on_create=custom_resource.AwsSdkCall(
                service="CognitoIdentityServiceProvider",
                action="adminAddUserToGroup",
                parameters={
                    "UserPoolId": self.user_pool.user_pool_id,
                    "Username": default_user_email,
                    "GroupName": "fleet-operator",
                },
                physical_resource_id=custom_resource.PhysicalResourceId.of("default-user-admin-group")
            ),
            policy=custom_resource.AwsCustomResourcePolicy.from_statements([
                iam.PolicyStatement(
                    actions=["cognito-idp:AdminAddUserToGroup"],
                    resources=[self.user_pool.user_pool_arn]
                )
            ])
        )
        add_to_admin_group_resource.node.add_dependency(set_demo_user_password)

        # -----------------------------------------------------------------------
        # Persona passwords for agent1, engineer, and kevin.dispatch
        # -----------------------------------------------------------------------
        # The three non-FleetManager demo personas each need a permanent password
        # applied to their Cognito account.  Their passwords live in the EXISTING
        # JSON secret `cms-<stage>-demo-persona-passwords` (keyed by email),
        # created and rotated 2026-08-05 by rotate_demo_login.py.
        #
        # ADOPTION CONTRACT (binding — must not be violated):
        #   We ADOPT this secret via Secret.from_secret_name_v2 rather than
        #   declaring a new `secretsmanager.Secret(...)` over the same name.
        #   Declaring a new Secret over an existing name would:
        #     (a) replace the secret, rotating the value CloudFormation generates,
        #         invalidating the 2026-08-05 logins; and
        #     (b) emit a AWS::SecretsManager::Secret with a GenerateSecretString
        #         that replaces the live JSON structure (keyed-by-email) with a
        #         flat random string — breaking the handler's JSON parse.
        #   Secret.from_secret_name_v2 produces NO CloudFormation resource in the
        #   template; it resolves at deploy time via a dynamic reference.
        #
        # on_update keying:
        #   `SecretVersionId` is resolved at synth time by _lookup_secret_version_id
        #   (same helper used for the FleetManager secret above).  When the secret
        #   is rotated (via rotate_demo_login.py --apply) the AWSCURRENT version id
        #   changes, so the next cdk synth sees a property diff → CloudFormation
        #   sends Update → the handler re-applies the new value to Cognito.
        #   This is identical to the FleetManager construct's keying, but uses the
        #   persona-passwords secret name.
        #
        # Spec ref: .kiro/specs/2026-08-05-cms-demo-identity-model/ task
        #   "Extend the CDK persona-password construct to all four personas"
        # Predecessor spec that shipped the FleetManager pattern:
        #   .kiro/specs/2026-08-04-cms-demo-credential-out-of-template/
        # -----------------------------------------------------------------------

        # Adopt the shared persona-passwords secret (JSON keyed by email).
        # No CloudFormation resource is created; the ARN is resolved via a
        # dynamic reference at deploy time.
        demo_persona_passwords_secret = secretsmanager.Secret.from_secret_name_v2(
            self,
            "DemoPersonaPasswordsSecret",
            secret_name=f"cms-{stage}-demo-persona-passwords",
        )

        # IAM role shared across the three persona-password setter Lambdas.
        # AWSLambdaBasicExecutionRole covers CloudWatch Logs.
        # Two additional statements scoped to exact ARNs:
        #   - GetSecretValue on the one persona-passwords secret
        #   - AdminSetUserPassword on the one user pool
        demo_persona_password_setter_role = iam.Role(
            self,
            "DemoPersonaPasswordSetterRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AWSLambdaBasicExecutionRole")
            ],
        )
        demo_persona_password_setter_role.add_to_policy(
            iam.PolicyStatement(
                actions=["secretsmanager:GetSecretValue"],
                # The `-??????` suffix wildcard is REQUIRED, not defensive.
                #
                # `Secret.from_secret_name_v2()` builds `.secret_arn` from the secret
                # NAME, so it carries no 6-character random suffix — Secrets Manager
                # appends one at creation. IAM ARN matching is exact with no implicit
                # trailing wildcard, so granting the suffix-less ARN authorises NOTHING:
                # GetSecretValue returns AccessDeniedException against the real secret.
                #
                # This is not hypothetical. Without the wildcard the prod deploy of
                # 2026-08-10T17:00Z failed — all three SetDemoPersonaPassword custom
                # resources raised ClientError and CloudFormation rolled the stack back,
                # which also reverted the FleetAPIFunction fail-open security fix that
                # deploy existed to ship. Re-deployed successfully at 17:12Z with this
                # wildcard in place. See
                # issues/2026-08-10-cms-persona-secret-arn-suffix-iam-mismatch/.
                #
                # The sibling `DemoPasswordSetterRole` above does not need this because
                # its secret is CDK-CREATED, so `Ref` resolves to the complete ARN. The
                # difference is adopted-vs-created, and it is easy to miss when copying
                # the working pattern onto an adopted secret.
                resources=[f"{demo_persona_passwords_secret.secret_arn}-??????"],
            )
        )
        demo_persona_password_setter_role.add_to_policy(
            iam.PolicyStatement(
                actions=["cognito-idp:AdminSetUserPassword"],
                resources=[self.user_pool.user_pool_arn],
            )
        )

        # Explicit log group — bounded retention so a future logging mistake does
        # not write to a never-expire group.
        demo_persona_password_setter_logs = logs.LogGroup(
            self,
            "DemoPersonaPasswordSetterLogs",
            log_group_name=f"/aws/lambda/cms-{stage}-demo-persona-password-setter",
            retention=logs.RetentionDays.ONE_WEEK,
        )

        # Inline Lambda: reads the JSON persona-passwords secret, extracts the
        # password for the named email, and calls adminSetUserPassword.
        #
        # Handler contract (same as DemoPasswordSetterFn above):
        #   - Reads SecretString as JSON, extracts password for Username.
        #   - Never logs the password value or any derivative.
        #   - Returns no Data (nothing retrievable via Fn::GetAtt).
        #   - Responds on every path including exceptions.
        #   - Scrubs exception text before passing to cfnresponse reason=.
        #   - Delete is a no-op success.
        #   - KeyError (email not in JSON) → FAILED with safe_reason, not a crash.
        demo_persona_password_setter_fn = lambda_.Function(
            self,
            "DemoPersonaPasswordSetterFn",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="index.handler",
            role=demo_persona_password_setter_role,
            timeout=Duration.minutes(2),
            log_group=demo_persona_password_setter_logs,
            code=lambda_.Code.from_inline(
                """
import boto3
import cfnresponse
import json
import logging

logger = logging.getLogger()
logger.setLevel(logging.INFO)

def handler(event, context):
    request_type = event.get('RequestType', '')
    props = event.get('ResourceProperties', {})
    secret_arn = props.get('SecretArn', '')
    user_pool_id = props.get('UserPoolId', '')
    username = props.get('Username', '')
    version_id = props.get('SecretVersionId', '')

    # Delete is a no-op: the Cognito user is removed with the pool.
    if request_type == 'Delete':
        cfnresponse.send(event, context, cfnresponse.SUCCESS, {})
        return

    logger.info(
        'DemoPersonaPasswordSetter: RequestType=%s Username=%s SecretVersionId=%s',
        request_type, username, version_id,
    )
    # First deploy of a stage/region: the operator-created persona-passwords
    # secret did not exist at synth (_lookup_secret_version_id returned ""), and
    # the persona users are seeded outside CDK after the pool exists. Nothing to
    # apply yet; failing here rolled back the whole cms-<stage>-ui stack on every
    # fresh deploy (issues/2026-12-10-clean-deploy-sources-primary-stage-env/,
    # G15 finding 8). Once the secret exists, the next deploy sees a version id
    # → property diff → Update → the password is applied.
    if not version_id:
        logger.warning('DemoPersonaPasswordSetter: persona-passwords secret absent at synth; skipping %s', username)
        cfnresponse.send(event, context, cfnresponse.SUCCESS, {})
        return
    try:
        sm = boto3.client('secretsmanager')
        raw = sm.get_secret_value(SecretId=secret_arn)['SecretString']
        passwords = json.loads(raw)

        if username not in passwords:
            safe_reason = (
                f'DemoPersonaPasswordSetter: Username {username!r} not found in '
                'persona-passwords secret (KeyError). Ensure rotate_demo_login.py '
                'has been run for this persona.'
            )
            logger.error('DemoPersonaPasswordSetter: %s', safe_reason)
            cfnresponse.send(event, context, cfnresponse.FAILED, {}, reason=safe_reason)
            return

        password = passwords[username]

        cognito = boto3.client('cognito-idp')
        cognito.admin_set_user_password(
            UserPoolId=user_pool_id,
            Username=username,
            Password=password,
            Permanent=True,
        )
        logger.info('DemoPersonaPasswordSetter: password set successfully for %s', username)
        # Return no Data — nothing must be retrievable via Fn::GetAtt.
        cfnresponse.send(event, context, cfnresponse.SUCCESS, {})
    except Exception as exc:
        # Scrub the exception text before surfacing it in CloudFormation events.
        # botocore InvalidPasswordException can echo policy detail; a naive
        # str(exc) in this path is the most likely accidental-disclosure route.
        exc_type = type(exc).__name__
        if getattr(exc, 'response', {}).get('Error', {}).get('Code') == 'UserNotFoundException':
            # Persona not seeded yet (seed_persona_users.py runs after the pool exists).
            logger.warning('DemoPersonaPasswordSetter: user %s not seeded yet; skipping', username)
            cfnresponse.send(event, context, cfnresponse.SUCCESS, {})
            return
        safe_reason = f'DemoPersonaPasswordSetter failed: {exc_type} (details redacted)'
        logger.error('DemoPersonaPasswordSetter error: %s', exc_type)
        cfnresponse.send(event, context, cfnresponse.FAILED, {}, reason=safe_reason)
"""
            ),
        )

        # Resolve the AWSCURRENT version id of the persona-passwords secret.
        # Same degrade-to-"" contract as the FleetManager helper above:
        #   - First deploy or no credentials → "" → spurious-but-idempotent Update
        #   - After rotate_demo_login.py --apply → new version id → real Update
        persona_passwords_version_id = _lookup_secret_version_id(
            f"cms-{stage}-demo-persona-passwords", self.region
        )

        # Persona accounts that live in the persona-passwords JSON secret.
        # Tuple: (logical_id_suffix, email, group_to_add)
        # group_to_add may be None if the persona's group assignment is
        # handled elsewhere or is not yet stable across both stages.
        _persona_accounts = [
            ("Agent",       "agent1@cms-fleet.io",           "agent"),
            ("Engineer",    "engineer@example.com",           "product-engineer"),
            ("Dispatcher",  "kevin.dispatch@example.com",    "dispatcher"),
        ]

        for _suffix, _email, _group in _persona_accounts:
            _set_password_resource = CustomResource(
                self,
                f"SetDemoPersonaPassword{_suffix}",
                service_token=demo_persona_password_setter_fn.function_arn,
                resource_type="Custom::CmsDemoPersonaPassword",
                properties={
                    # SecretArn: the adopted persona-passwords secret ARN.
                    # Allowed in _CREDENTIAL_KEY_ALLOWLIST (ARN, not a value).
                    "SecretArn": demo_persona_passwords_secret.secret_arn,
                    "UserPoolId": self.user_pool.user_pool_id,
                    # Username identifies which JSON key to extract.
                    "Username": _email,
                    # SecretVersionId keys on_update so a rotation triggers
                    # a CloudFormation Update → handler re-applies the new value.
                    "SecretVersionId": persona_passwords_version_id,
                },
            )
            # Dependency: the persona user must exist before the password is set.
            # The three personas are seeded by seed_persona_users.py outside CDK,
            # so there is no create-user custom resource to depend on here.
            # The password-setter depends on the adopted secret reference being
            # resolved, which is implicit (from_secret_name_v2 has no construct
            # dependency to add).

        # Location Services resources are created above
        
        CfnOutput(
            self, "UserPoolId",
            value=self.user_pool.user_pool_id,
            export_name=f"{construct_id}-user-pool-id"
        )
        
        CfnOutput(
            self, "UserPoolClientId",
            value=self.user_pool_client.user_pool_client_id,
            export_name=f"{construct_id}-user-pool-client-id"
        )
        
        CfnOutput(
            self, "IdentityPoolId",
            value=self.identity_pool.ref,
            export_name=f"{construct_id}-identity-pool-id"
        )
        
        CfnOutput(
            self, "CloudFrontURL",
            value=f"https://{self.distribution.distribution_domain_name}",
            export_name=f"{construct_id}-cloudfront-url"
        )

        # Surface the friendly URL when a custom domain is configured.
        # Operators typically share this URL with users instead of the
        # CloudFront default domain. Gated on `ui_custom_domain_attached`
        # so a region-guarded skip does NOT publish a misleading URL that
        # points at the home-region distribution.
        if ui_custom_domain_attached:
            CfnOutput(
                self, "CustomDomainURL",
                value=f"https://{ui_custom_domain}",
                export_name=f"{construct_id}-custom-domain-url"
            )
        
        CfnOutput(
            self, "APIEndpoint",
            value=self.api.url,
            export_name=f"{construct_id}-api-endpoint"
        )
        
        # Default user credentials
        CfnOutput(
            self, "DefaultUserEmail",
            value=default_user_email,
            description="Default user email for Fleet Manager login"
        )
        
        CfnOutput(
            self, "DemoUserPasswordSecretArn",
            value=demo_password_secret.secret_arn,
            description=(
                "ARN of the Secrets Manager secret holding the demo user password. "
                "Retrieve with: aws secretsmanager get-secret-value "
                "--secret-id cms-<stage>-demo-user-password --query SecretString --output text"
            ),
            export_name=f"{construct_id}-demo-password-secret-arn",
        )
        
        CfnOutput(
            self, "RouteCalculatorName",
            value=self.route_calculator_name,
            description="Location Services route calculator name for telemetry simulation"
        )
        
        # Location Services outputs
        CfnOutput(
            self, "LocationServicesMapName",
            value=self.map.ref,
            description="Amazon Location Services Map name",
            export_name=f"{construct_id}-map-name"
        )
        
        CfnOutput(
            self, "LocationServicesPlaceIndexName", 
            value=self.place_index.ref,
            description="Amazon Location Services Place Index name",
            export_name=f"{construct_id}-place-index-name"
        )

        # Synth-time guard: fail closed if any plaintext credential reaches the
        # template.  Called LAST so all constructs are in the tree.
        # See _assert_no_plaintext_credential_in_template docstring for why this is
        # non-optional and why it implements BOTH the value check and the shape check.
        _assert_no_plaintext_credential_in_template(self)

