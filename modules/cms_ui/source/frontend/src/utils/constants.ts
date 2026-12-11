// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

export const API_NAME = "api";
export const APP_TRADEMARK_NAME = "Connected Mobility Intelligence";

export const DELAY_AFTER_DELETE_MS = 2000; // 2 seconds

export const UI_ROUTES = {
  ROOT: "/",
  FLEET_MANAGEMENT: "/fleets/management",
  FLEET_VEHICLES_MAP: "/fleets/vehicles-map",
  FLEET_SIMULATION: "/fleets/simulation",
  FLEET_CREATE: "/fleets/create",
  FLEET_EDIT: "/fleets/edit",
  VEHICLE_MANAGEMENT: "/vehicles/management",
  VEHICLE_DASHBOARD: "/vehicles/dashboard",
  VEHICLE_CREATE: "/vehicles/create",
  VEHICLE_EDIT: "/vehicles/edit",
  VEHICLE_DETAIL: "/vehicles/management",
  TRIP_DETAIL: "/vehicles/management/:vehicleId/trips/:tripId",
  CAMPAIGN_MANAGEMENT: "/campaigns/management",
  CAMPAIGN_CREATE: "/campaigns/create",
  CAMPAIGN_EDIT: "/campaigns/edit",
  ALERTS_SAFETY: "/alerts/safety",
  ALERTS_MAINTENANCE: "/alerts/maintenance",
  SETTINGS: "/settings",
  PROFILE: "/profile",
  
  FLEETWISE_CAMPAIGN_DETAIL: "/fleetwise/campaigns/detail",
  // AWS IoT FleetWise routes
  FLEETWISE_SIGNAL_CATALOG: "/fleetwise/signal-catalog",
  FLEETWISE_VEHICLE_MODELS: "/fleetwise/vehicle-models",
  FLEETWISE_VEHICLE_MODEL_DETAIL: "/fleetwise/vehicle-models/detail",
  FLEETWISE_CAMPAIGNS: "/fleetwise/campaigns",
  
  // Device Management routes
  IOT_STATUS_OVERVIEW: "/iot-status-overview",
  IOT_CLIENT_LIST: "/iot-client-list",
  IOT_RETAIN_MESSAGE_LIST: "/iot-retain-message-list",
  IOT_RULE_LIST: "/iot-rule-list",
  IOT_LOG_TRACE: "/iot-log-trace",
  
  // Analytics routes
  DRIVER_BEHAVIOR: "/driver-behavior",
  GEOFENCE_EVENTS: "/geofence-events",
  
  // Data Processing routes
  DATA_PROCESSING: "/data-processing",

  // Fleet Intelligence overview — the landing page (spec 2026-10-01-fi-overview-dashboard)
  FI_OVERVIEW: "/fleet-intelligence/overview",

  // Agent Workspace (Connect CCP + Nova Sonic handover)
  PM_COMPLIANCE: "/pm-compliance",
  AGENT_WORKSPACE: "/agent-workspace",


};

// Cognito User Pool Groups
// Canonical group definitions live in deployment/stacks/ui_stack.py:243-258
// (platform-admin / fleet-operator / fleet-viewer). The legacy ADMIN + AGENT
// keys below have App.tsx consumers (lines 1364 + 1415) and are kept as-is
// pending a separate role-reconciliation pass — see spec
// .kiro/specs/2026-06-09-cms-fleet-manager-cognito-role/decisions.md.
// FLEET_MANAGER and PRODUCT_ENGINEER were removed 2026-06-09 (zero consumers).
export const USER_GROUPS = {
  PLATFORM_ADMIN: "platform-admin",
  FLEET_OPERATOR: "fleet-operator",
  FLEET_VIEWER: "fleet-viewer",
  ADMIN: "admin",
  AGENT: "agent",
  CONNECT_AGENT: "connect-agent",
  // Dispatcher — narrow, READ-ONLY monitoring persona. Sees exactly:
  // Vehicles, Vehicle Map, Fleets, Drivers, Service, Safety in the
  // sidebar (no dividers, no Settings link — the top-nav gear icon
  // remains for theme/sim prefs). Added 2026-07-17 for the prod
  // demo persona kevin.dispatch@example.com — see spec
  // .kiro/specs/2026-07-17-cms-dispatcher-persona-nav-scope/.
  DISPATCHER: "dispatcher",
} as const;

export const ERROR_MESSAGES = {
  UNAUTHORIZED: "Request failed with status code 403",
};

export const LANDING_PAGE_URL =
  "https://aws.amazon.com/solutions/implementations/connected-mobility-solution-on-aws/";

export const FEEDBACK_ISSUES_URL =
  "https://github.com/aws-solutions/connected-mobility-solution-on-aws/issues/new/choose";

export const IG_ROOT =
  "https://docs.aws.amazon.com/guidance/latest/connected-mobility-on-aws/solution-overview.html";
export const IG_URLS = {
  SUPPORT: `${IG_ROOT}/contact-aws-support.html`,
};
