// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Runtime configuration module.
 *
 * Values are read from window.runtimeConfig, which is populated by
 * /runtime-config.js at boot time (see index.html <script src="/runtime-config.js">).
 *
 * None of these values are baked into the Vite build artefact.  A redeploy of
 * only runtime-config.js (via BucketDeployment with no-cache headers) is
 * sufficient to rotate credentials without rebuilding the bundle.
 *
 * Spec: .kiro/specs/2026-09-03-cms-connected-services-portal/spec.md
 * DMS lesson F6: missing runtime-config.js injection caused sign-in failure.
 */

export interface RuntimeConfig {
  readonly cognitoUserPoolId: string;
  readonly cognitoClientId: string;
  /** AWS region for the Cognito user pool. Derived from the pool ID in the CDK stack. */
  readonly cognitoRegion?: string;
  readonly cognitoDomain: string;
  /**
   * Connected Services API base URL.
   *
   * The key name must match what ConnectedServicesUiStack writes into
   * runtime-config.js verbatim. This field was declared as `apiEndpoint` until
   * 2026-09-06 while the stack emitted `connectedServicesApiEndpoint`, so the type
   * promised a `string` that was always `undefined` at runtime. Nothing read it, so
   * nothing broke — the fixture-backed release makes no API calls — but the lie would
   * have surfaced as an undefined-URL fetch the moment the API was wired.
   * `runtimeConfigContract.test.ts` now asserts this interface against the stack source.
   */
  readonly connectedServicesApiEndpoint: string;
  /**
   * Connected Services subscription-plane API base URL (spec
   * `2026-09-10-cms-connected-services-subscriptions` T3.5). Consumed by
   * `DataProductsView` when it fetches the real product catalog. Empty
   * string when the subscriptions stack is not deployed — the UI falls
   * back to its fixture catalog rather than making an undefined-URL fetch.
   */
  readonly subscriptionsApiEndpoint: string;
  /**
   * Simulation API base URL (spec
   * `2026-09-12-cs-simulator-oem2-manifest-path` T7.4). Consumed by the
   * simulate-vehicle view when it calls the simulation REST endpoints.
   * Empty string when the simulation stack is not deployed — the view
   * degrades honestly rather than fetching `undefined/...`.
   * Sourced from SimulationApiUrl CfnOutput (simulation_stack.py:1163).
   */
  readonly simulationApiEndpoint: string;
  /**
   * Data-processing API base URL (spec
   * `2026-09-14-cs-portal-data-model-backend` G2). Consumed by the Data
   * Model screens (Signal Catalog, ECUs, Vehicle Models, Decoder Manifests).
   * Empty string when the data-processing endpoint is not threaded — the
   * screens degrade to "not configured" rather than fetching from an
   * undefined URL. The same absent-means-disabled contract as
   * `subscriptionsApiEndpoint` (T3.5).
   *
   * The runtime-config.js key name is `dataProcessingApiEndpoint`, matching
   * the camelCase convention used by the other four endpoints. It is
   * populated by `ConnectedServicesUiStack` from CDK context key
   * `connectedServicesUiDataProcessingApiEndpoint` — T1.2 threads the full
   * chain from staging.env through the Makefile and CDK to here.
   */
  readonly dataProcessingApiEndpoint: string;
  /**
   * OTA API base URL (SDV OTA v1a T7.2-T7.5): OtaStack's `OtaApiUrl` output,
   * ending in `/api/v1/ota`. Consumed by `api/otaClient.ts` for the Software
   * screens (Catalog, Bundles, OTA Campaigns, Rollout Monitor, Vehicle Software
   * History). Empty string when OtaStack is not deployed: the screens say
   * "not configured". Populated by `ConnectedServicesUiStack` from CDK context
   * `connectedServicesUiOtaApiEndpoint` (staging.env
   * `CONNECTED_SERVICES_UI_OTA_API_ENDPOINT`).
   */
  readonly otaApiEndpoint?: string;
  /**
   * The Cognito group the OTA API treats as the platform-admin role (SDV OTA v1a
   * D34; security g7a c1 W1): OtaStack's `OTA_ADMIN_GROUP`. The Software screens use
   * it only to show or hide actions (`auth.isOtaAdmin`); the OTA API enforces it.
   * Absent means `platform-admin`. Written by `ConnectedServicesUiStack` from the value
   * app.py resolves once for both stacks (context `otaAdminGroup`, env or
   * config/<stage>.env `OTA_ADMIN_GROUP`).
   */
  readonly otaAdminGroup?: string;
  /**
   * Whether the portal's app client accepts email/password sign-in (spec
   * `2026-12-14-cs-portal-federate-client`). `false` when the portal signs in with its
   * Federate-only client: the sign-in page then shows only the Federate button, because
   * Cognito would refuse the password form. Absent means `true`. Written by
   * `ConnectedServicesUiStack` from context `connectedServicesUiPasswordSignIn`, which
   * `make deploy-connected-services` reads from the client's own auth flows.
   */
  readonly passwordSignIn?: boolean;
  /**
   * The Cognito identity provider the Hosted UI redirect names (`identity_provider`),
   * read from the portal's app client by `make deploy-connected-services` (setting
   * `CS_PORTAL_IDENTITY_PROVIDER`; issue 2026-12-15-cs-portal-signin-runbook-override).
   * Absent or empty: the redirect names no provider and the Hosted UI shows its own choice.
   */
  readonly identityProvider?: string;
  /**
   * Text of the provider-only sign-in button (setting `CS_PORTAL_SIGN_IN_LABEL`).
   * Absent or empty: "Sign in with single sign-on".
   */
  readonly signInLabel?: string;
  /**
   * Fully-qualified Kafka rule name for the Meridian EV product simulation
   * (spec `2026-09-12-cs-simulator-oem2-manifest-path` T7.4a).
   *
   * Emitted by ConnectedServicesUiStack as
   * `cms_{stage}_cs_product_meridian_ev_rule`, where `stage` is the deployment
   * stage (e.g. `cms_staging_cs_product_meridian_ev_rule`).
   *
   * The simulate-vehicle client sends this as `rule_name` in the POST /start
   * body so the simulation Lambda publishes to the OEM2 manifest-path topic
   * rather than the CMS-native default. An empty value signals "do not send
   * rule_name" — the Lambda applies the CMS-native default rather than
   * receiving an empty string.
   */
  readonly simulationProductRuleName: string;
  readonly callbackOrigin: string;
}

declare global {
  interface Window {
    runtimeConfig?: RuntimeConfig;
  }
}

/**
 * Return the runtime configuration or throw if it has not been injected.
 *
 * Throws rather than returning a partial config so that a missing
 * runtime-config.js produces a clear error at initialisation time rather than
 * a silent auth failure later (DMS lesson F6).
 */
export function getRuntimeConfig(): RuntimeConfig {
  const cfg = window.runtimeConfig;
  if (!cfg) {
    throw new Error(
      "window.runtimeConfig is not set. " +
        "Ensure /runtime-config.js is deployed and loaded before the app bundle. " +
        "See index.html <script src=\"/runtime-config.js\"> and " +
        "ConnectedServicesUiStack BucketDeployment."
    );
  }
  return cfg;
}
