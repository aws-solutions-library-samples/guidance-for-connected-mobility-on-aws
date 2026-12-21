// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * pageConfig.ts — route-to-config map for Connected Services portal page chrome.
 *
 * Spec: .kiro/specs/2026-09-04-cms-connected-services-portal-v2/spec.md D9
 * Modelled on: DMS frontend/src/components/commons/pageConfig.ts (read-only)
 *
 * Every registry path maps to a {title, description, breadcrumbs} triple.
 * Parameterised sub-routes (/connectivity/subscriber-lookup/:vin,
 * /software/workbench/:signalId) resolve to their parent entry.
 * The fallback for unknown paths returns a non-empty title — a blank banner
 * ships silently, which is the failure mode this guard is here to prevent.
 *
 * ## No API imports
 * This file has zero runtime dependencies beyond its own types.
 */

import type { BreadcrumbGroupProps } from "@cloudscape-design/components";

export interface PageConfig {
  title: string;
  description: string;
  breadcrumbs: BreadcrumbGroupProps.Item[];
}

// ── Root crumb (shared by all non-landing routes) ─────────────────────────────

const ROOT_CRUMB: BreadcrumbGroupProps.Item = {
  text: "Connected Services",
  href: "/",
};

// ── Section crumbs ─────────────────────────────────────────────────────────────

const VEHICLES_CRUMB: BreadcrumbGroupProps.Item = {
  text: "Vehicles",
  href: "/vehicles",
};

const CONNECTIVITY_CRUMB: BreadcrumbGroupProps.Item = {
  text: "Connectivity",
  href: "/connectivity/fleet-health",
};

// Each section crumb links to a screen in its own section. Software, Manufacturing and
// Sales pointed at Signal Detection, Build & Order and Feature Catalog until those were
// dropped 2026-10-26; they now point at the section's first remaining screen.
const SOFTWARE_CRUMB: BreadcrumbGroupProps.Item = {
  text: "Software",
  href: "/software/workbench",
};

const DIAGNOSTICS_CRUMB: BreadcrumbGroupProps.Item = {
  text: "Population Diagnostics",
  href: "/diagnostics/fault-patterns",
};

const MANUFACTURING_CRUMB: BreadcrumbGroupProps.Item = {
  text: "Manufacturing & Lifecycle",
  href: "/manufacturing/factory-registration",
};

const DATA_MODEL_CRUMB: BreadcrumbGroupProps.Item = {
  text: "Data Model",
  href: "/data-model/signals",
};

const SALES_CRUMB: BreadcrumbGroupProps.Item = {
  text: "Sales & Subscriptions",
  href: "/sales/connectivity-plans",
};

const COMPLIANCE_CRUMB: BreadcrumbGroupProps.Item = {
  text: "Markets & Compliance",
  href: "/compliance/market-posture",
};

// ── Route map ─────────────────────────────────────────────────────────────────

const ROUTE_MAP: Record<string, PageConfig> = {
  // ── Vehicles ──────────────────────────────────────────────────────────────
  "/vehicles": {
    title: "Vehicles",
    description:
      "Managed vehicles on this platform — filter by VIN to narrow the list",
    breadcrumbs: [ROOT_CRUMB, { text: "Vehicles", href: "/vehicles" }],
  },

  // ── Command Center ────────────────────────────────────────────────────────
  "/": {
    title: "Command Center",
    description:
      "Cross-domain fleet overview — connectivity, software, quality, and pending approvals",
    breadcrumbs: [ROOT_CRUMB],
  },

  // ── Connectivity ──────────────────────────────────────────────────────────
  "/connectivity/fleet-health": {
    title: "Fleet Health",
    description:
      "Connectivity state by market — connected, degraded, NTN-fallback, and unreachable",
    breadcrumbs: [
      ROOT_CRUMB,
      CONNECTIVITY_CRUMB,
      { text: "Fleet Health", href: "/connectivity/fleet-health" },
    ],
  },

  "/connectivity/subscriber-lookup": {
    title: "Subscriber Lookup",
    description:
      "Search by VIN, ICCID, or IMSI to inspect binding, state, and root-cause diagnostics",
    breadcrumbs: [
      ROOT_CRUMB,
      CONNECTIVITY_CRUMB,
      { text: "Subscriber Lookup", href: "/connectivity/subscriber-lookup" },
    ],
  },

  "/connectivity/policy": {
    title: "Policy & Control",
    description:
      "APN configuration, traffic priority, geo-fencing, and QoS policy authoring",
    breadcrumbs: [
      ROOT_CRUMB,
      CONNECTIVITY_CRUMB,
      { text: "Policy & Control", href: "/connectivity/policy" },
    ],
  },

  "/connectivity/rate-plans": {
    title: "Rate Plans",
    description:
      "Plan catalogue, fleet assignments, usage tracking, and billing-owner management",
    breadcrumbs: [
      ROOT_CRUMB,
      CONNECTIVITY_CRUMB,
      { text: "Rate Plans", href: "/connectivity/rate-plans" },
    ],
  },

  // ── Software ──────────────────────────────────────────────────────────────
  "/software/workbench": {
    title: "Diagnosis Workbench",
    description:
      "An investigation of a fault pattern — its root cause, the design options, and the decision",
    breadcrumbs: [
      ROOT_CRUMB,
      SOFTWARE_CRUMB,
      { text: "Diagnosis Workbench", href: "/software/workbench" },
    ],
  },

  "/software/campaigns": {
    title: "Campaigns",
    description:
      "Software campaigns from the engineering data — generated history and issued campaigns",
    breadcrumbs: [
      ROOT_CRUMB,
      SOFTWARE_CRUMB,
      { text: "Campaigns", href: "/software/campaigns" },
    ],
  },

  "/software/rollout": {
    title: "Rollout Monitor",
    description: "One OTA campaign's rollout: cars per wave and state, failure rate against its threshold, halts",
    breadcrumbs: [
      ROOT_CRUMB,
      SOFTWARE_CRUMB,
      { text: "Rollout Monitor", href: "/software/rollout" },
    ],
  },

  "/software/catalog": {
    title: "Software Catalog",
    description: "Registered package versions per target: artifact digest, size, hardware and rollback counter",
    breadcrumbs: [
      ROOT_CRUMB,
      SOFTWARE_CRUMB,
      { text: "Software Catalog", href: "/software/catalog" },
    ],
  },

  "/software/bundles": {
    title: "Bundles",
    description: "Bundle versions by channel, their SiL results and evidence, and PROD promotion",
    breadcrumbs: [
      ROOT_CRUMB,
      SOFTWARE_CRUMB,
      { text: "Bundles", href: "/software/bundles" },
    ],
  },

  "/software/ota-campaigns": {
    title: "OTA Campaigns",
    description: "Over-the-air rollouts: cohort, waves, install rules, thresholds, and the two-person start",
    breadcrumbs: [
      ROOT_CRUMB,
      SOFTWARE_CRUMB,
      { text: "OTA Campaigns", href: "/software/ota-campaigns" },
    ],
  },

  "/software/history": {
    title: "Vehicle Software History",
    description: "Every OTA campaign that reached one vehicle, with versions before and after",
    breadcrumbs: [
      ROOT_CRUMB,
      SOFTWARE_CRUMB,
      { text: "Vehicle Software History", href: "/software/history" },
    ],
  },

  // ── Population Diagnostics ────────────────────────────────────────────────
  "/diagnostics/fault-patterns": {
    title: "Fault Patterns",
    description:
      "Fault patterns across managed vehicles — causes, rates and affected vehicles",
    breadcrumbs: [
      ROOT_CRUMB,
      DIAGNOSTICS_CRUMB,
      { text: "Fault Patterns", href: "/diagnostics/fault-patterns" },
    ],
  },

  "/diagnostics/quality-signals": {
    title: "Quality Signals",
    description:
      "Early warnings by code family and cohort, and the vehicle health rollup",
    breadcrumbs: [
      ROOT_CRUMB,
      DIAGNOSTICS_CRUMB,
      { text: "Quality Signals", href: "/diagnostics/quality-signals" },
    ],
  },

  "/diagnostics/digital-thread": {
    title: "Digital Thread",
    description:
      "Engineering decisions that link fault patterns to remediation campaigns",
    breadcrumbs: [
      ROOT_CRUMB,
      DIAGNOSTICS_CRUMB,
      { text: "Digital Thread", href: "/diagnostics/digital-thread" },
    ],
  },

  // ── Manufacturing & Lifecycle ─────────────────────────────────────────────
  "/manufacturing/factory-registration": {
    title: "Factory Registration",
    description:
      "VIN-batch provisioning — bind TCU, assign SIM profile, and register connectivity",
    breadcrumbs: [
      ROOT_CRUMB,
      MANUFACTURING_CRUMB,
      { text: "Factory Registration", href: "/manufacturing/factory-registration" },
    ],
  },

  "/manufacturing/homologation": {
    title: "Homologation",
    description:
      "RXSWIN registry and type-approval tracking for each market and software baseline",
    breadcrumbs: [
      ROOT_CRUMB,
      MANUFACTURING_CRUMB,
      { text: "Homologation", href: "/manufacturing/homologation" },
    ],
  },

  "/manufacturing/ownership-transfer": {
    title: "Ownership Transfer",
    description:
      "Subscriber re-binding and vehicle handover — retail to fleet, fleet to fleet",
    breadcrumbs: [
      ROOT_CRUMB,
      MANUFACTURING_CRUMB,
      { text: "Ownership Transfer", href: "/manufacturing/ownership-transfer" },
    ],
  },

  "/manufacturing/stop-ship": {
    title: "Stop-Ship / Stop-Sale",
    description:
      "Authorise and track stop-ship and stop-sale holds with OEM-approval workflow",
    breadcrumbs: [
      ROOT_CRUMB,
      MANUFACTURING_CRUMB,
      { text: "Stop-Ship / Stop-Sale", href: "/manufacturing/stop-ship" },
    ],
  },

  // ── Sales & Subscriptions ─────────────────────────────────────────────────
  "/sales/connectivity-plans": {
    title: "Connectivity Plans",
    description:
      "Plan entitlements, market-tier assignments, and subscriber binding overview",
    breadcrumbs: [
      ROOT_CRUMB,
      SALES_CRUMB,
      { text: "Connectivity Plans", href: "/sales/connectivity-plans" },
    ],
  },

  "/sales/data-products": {
    title: "Data Products",
    description: "The data products available to subscribers on this platform",
    breadcrumbs: [
      ROOT_CRUMB,
      SALES_CRUMB,
      { text: "Data Products", href: "/sales/data-products" },
    ],
  },

  "/data-model/simulate-vehicle": {
    title: "Simulate Vehicle",
    description:
      "Exercise a vehicle model against its decoder manifest — start a single-vehicle simulation session and monitor emitted telemetry",
    breadcrumbs: [
      ROOT_CRUMB,
      DATA_MODEL_CRUMB,
      { text: "Simulate Vehicle", href: "/data-model/simulate-vehicle" },
    ],
  },

  "/sales/subscribers": {
    title: "Subscribers",
    description:
      "Every subscriber holding a subscription on this platform, with the products they hold and their enrolled VINs",
    breadcrumbs: [
      ROOT_CRUMB,
      SALES_CRUMB,
      { text: "Subscribers", href: "/sales/subscribers" },
    ],
  },

  "/sales/grants": {
    title: "Grants",
    description:
      "Which vehicles and fleets each data product is granted for, and whether a subscriber receives them",
    breadcrumbs: [
      ROOT_CRUMB,
      SALES_CRUMB,
      { text: "Grants", href: "/sales/grants" },
    ],
  },

  "/data-model/signals": {
    title: "Signal Catalog",
    description:
      "Atomic telemetry channels — the raw ingredients data products bundle",
    breadcrumbs: [
      ROOT_CRUMB,
      DATA_MODEL_CRUMB,
      { text: "Signal Catalog", href: "/data-model/signals" },
    ],
  },

  "/data-model/vehicle-models": {
    title: "Vehicle Models",
    description:
      "Vehicle platforms and the curated signal subsets each emits",
    breadcrumbs: [
      ROOT_CRUMB,
      DATA_MODEL_CRUMB,
      { text: "Vehicle Models", href: "/data-model/vehicle-models" },
    ],
  },

  "/data-model/ecus": {
    title: "ECUs",
    description:
      "Electronic Control Units — hardware sources of signals, targets of firmware campaigns",
    breadcrumbs: [
      ROOT_CRUMB,
      DATA_MODEL_CRUMB,
      { text: "ECUs", href: "/data-model/ecus" },
    ],
  },

  "/data-model/decoder-manifests": {
    title: "Decoder Manifests",
    description:
      "Versioned decoding recipes — how FleetWise translates raw bus frames into signals",
    breadcrumbs: [
      ROOT_CRUMB,
      DATA_MODEL_CRUMB,
      { text: "Decoder Manifests", href: "/data-model/decoder-manifests" },
    ],
  },

  "/data-model/data-collection-campaigns": {
    title: "Data Collection Campaigns",
    description:
      "Campaigns that govern what telemetry signals a vehicle collects",
    breadcrumbs: [
      ROOT_CRUMB,
      DATA_MODEL_CRUMB,
      { text: "Data Collection Campaigns", href: "/data-model/data-collection-campaigns" },
    ],
  },

  // Critical Events (spec 2026-12-08-critical-events-engine D11, T4.6). Added by prompt 267:
  // the screen shipped in 9518bddc5 without a ROUTE_MAP entry, so it showed the fallback
  // "Connected Services" banner with a lone root crumb.
  "/data-model/critical-events": {
    title: "Critical Events",
    description:
      "P0 critical-event rules and the episodes they opened — read-only",
    breadcrumbs: [
      ROOT_CRUMB,
      DATA_MODEL_CRUMB,
      { text: "Critical Events", href: "/data-model/critical-events" },
    ],
  },

  // ── Markets & Compliance ──────────────────────────────────────────────────
  "/compliance/market-posture": {
    title: "Market Posture",
    description:
      "Jurisdiction matrix — regional compliance status and market-entry readiness",
    breadcrumbs: [
      ROOT_CRUMB,
      COMPLIANCE_CRUMB,
      { text: "Market Posture", href: "/compliance/market-posture" },
    ],
  },

  "/compliance/consent": {
    title: "Consent & Privacy",
    description:
      "Consent from each data subject per purpose, a vehicle's consent history, and data subject requests",
    breadcrumbs: [
      ROOT_CRUMB,
      COMPLIANCE_CRUMB,
      { text: "Consent & Privacy", href: "/compliance/consent" },
    ],
  },

  "/compliance/audit-log": {
    title: "Audit Log",
    description:
      "Immutable event stream — operator actions, state changes, and policy decisions",
    breadcrumbs: [
      ROOT_CRUMB,
      COMPLIANCE_CRUMB,
      { text: "Audit Log", href: "/compliance/audit-log" },
    ],
  },
};

// ── Fallback ──────────────────────────────────────────────────────────────────
//
// The fallback must return a non-empty title. A blank banner ships silently —
// no user reports it as a crash, but every visitor sees a broken header.

const FALLBACK_CONFIG: PageConfig = {
  title: "Connected Services",
  description: "",
  breadcrumbs: [ROOT_CRUMB],
};

// ── getPageConfig ─────────────────────────────────────────────────────────────

/**
 * Return the page config for the given pathname.
 *
 * Handles:
 * - Exact matches for all registry paths
 * - /vehicles/:vin sub-route → vehicle record detail page chrome
 * - /connectivity/subscriber-lookup/:vin sub-route → resolved as
 *   /connectivity/subscriber-lookup (same screen, detail state)
 * - /software/workbench/:signalId sub-route → resolved as /software/workbench
 * - All unknown paths → FALLBACK_CONFIG (non-empty title guaranteed)
 */
export function getPageConfig(pathname: string): PageConfig {
  // Exact match — covers all named routes
  if (ROUTE_MAP[pathname]) {
    return ROUTE_MAP[pathname];
  }

  // /vehicles/:vin — vehicle record detail (spec 8.2 G8-D16)
  if (pathname.startsWith("/vehicles/")) {
    // Extract and decode the VIN from the path for the breadcrumb (G8-D13).
    const rawVin = pathname.slice("/vehicles/".length).split("?")[0] ?? "";
    // Only match exactly one path segment (G8-D16): a rawVin containing "/" is a
    // multi-segment path that React Router sends to NotFound — it should not render
    // the record chrome (S5).
    // An empty rawVin is /vehicles/ (the list with a trailing slash): React Router
    // shows the list there, so return the list config (B-S5).
    if (rawVin.includes("/")) {
      return FALLBACK_CONFIG;
    }
    if (rawVin.length === 0) {
      return ROUTE_MAP["/vehicles"];
    }
    // A malformed escape (e.g. "%E0%A4%A") makes decodeURIComponent throw; this runs
    // in AppShell's render, so fall back to the raw segment instead of crashing.
    let vin = rawVin || "Vehicle";
    try {
      vin = rawVin ? decodeURIComponent(rawVin) : "Vehicle";
    } catch {
      vin = rawVin;
    }
    return {
      title: "Vehicle record",
      description: "Health, software, data collection, and simulation history for one vehicle",
      breadcrumbs: [
        ROOT_CRUMB,
        VEHICLES_CRUMB,
        { text: vin, href: pathname },
      ],
    };
  }

  // /connectivity/subscriber-lookup/:vin — same banner as the lookup screen
  if (pathname.startsWith("/connectivity/subscriber-lookup/")) {
    return ROUTE_MAP["/connectivity/subscriber-lookup"];
  }

  // /software/workbench/:signalId — same banner as the workbench screen
  if (pathname.startsWith("/software/workbench/")) {
    return ROUTE_MAP["/software/workbench"];
  }

  // /software/ota-campaigns/:campaignId and /software/history/:vin — the parent screen's banner
  if (pathname.startsWith("/software/ota-campaigns/")) {
    return ROUTE_MAP["/software/ota-campaigns"];
  }
  if (pathname.startsWith("/software/history/")) {
    return ROUTE_MAP["/software/history"];
  }

  // /diagnostics/fault-patterns/:patternId — fault pattern detail (stage D task 8.3b)
  if (pathname.startsWith("/diagnostics/fault-patterns/")) {
    return {
      title: "Fault pattern detail",
      description:
        "Ranked candidate causes, rate comparison, affected-VIN sample, and investigation controls for one fault pattern",
      breadcrumbs: [
        ROOT_CRUMB,
        DIAGNOSTICS_CRUMB,
        { text: "Fault Patterns", href: "/diagnostics/fault-patterns" },
        { text: "Detail", href: pathname },
      ],
    };
  }

  // /diagnostics/digital-thread/:threadId — digital thread detail (stage D task 8.3e)
  if (pathname.startsWith("/diagnostics/digital-thread/")) {
    return {
      title: "Digital thread detail",
      description:
        "Anomaly, evidence, decision, affected VINs, and campaign links for one engineering decision",
      breadcrumbs: [
        ROOT_CRUMB,
        DIAGNOSTICS_CRUMB,
        { text: "Digital Thread", href: "/diagnostics/digital-thread" },
        { text: "Detail", href: pathname },
      ],
    };
  }

  // /sales/subscribers/:consumerId — subscriber detail (real data since 2026-10-02)
  if (pathname.startsWith("/sales/subscribers/")) {
    return {
      title: "Subscriber detail",
      description:
        "One subscriber's subscriptions and the vehicles in their scope",
      breadcrumbs: [
        ROOT_CRUMB,
        SALES_CRUMB,
        { text: "Subscribers", href: "/sales/subscribers" },
        { text: "Detail", href: pathname },
      ],
    };
  }

  // /data-model/signals/:signalId — signal detail (stub pass 2026-09-14; moved from /sales/signals/)
  if (pathname.startsWith("/data-model/signals/")) {
    return {
      title: "Signal detail",
      description:
        "One signal's specification and the data products that bundle it",
      breadcrumbs: [
        ROOT_CRUMB,
        DATA_MODEL_CRUMB,
        { text: "Signal Catalog", href: "/data-model/signals" },
        { text: "Detail", href: pathname },
      ],
    };
  }

  // /data-model/vehicle-models/:modelId — vehicle model detail (stub pass 2026-09-14 Data Model extension)
  if (pathname.startsWith("/data-model/vehicle-models/")) {
    return {
      title: "Vehicle model detail",
      description:
        "One vehicle model's signals emitted, ECUs installed, and compatible data products",
      breadcrumbs: [
        ROOT_CRUMB,
        DATA_MODEL_CRUMB,
        { text: "Vehicle Models", href: "/data-model/vehicle-models" },
        { text: "Detail", href: pathname },
      ],
    };
  }

  // /data-model/decoder-manifests/:manifestId — decoder manifest detail (stub pass 2026-09-14 Data Model extension)
  if (pathname.startsWith("/data-model/decoder-manifests/")) {
    return {
      title: "Decoder manifest detail",
      description:
        "Signal mappings, ECU coverage, and vehicle models using this manifest version",
      breadcrumbs: [
        ROOT_CRUMB,
        DATA_MODEL_CRUMB,
        { text: "Decoder Manifests", href: "/data-model/decoder-manifests" },
        { text: "Detail", href: pathname },
      ],
    };
  }

  // /data-model/data-collection-campaigns/:campaignName — campaign detail
  // (spec 2026-09-20-cs-campaigns-screen-restructure T3.1)
  //
  // Without this branch the route falls through to FALLBACK_CONFIG, whose title is
  // "Connected Services" with a lone root crumb — which is exactly what the detail view
  // showed on its first staging deploy. Every other parameterised detail route has a branch
  // here; this one was added with the route and the branch was not. Found by user UAT.
  if (pathname.startsWith("/data-model/data-collection-campaigns/")) {
    return {
      title: "Campaign detail",
      description:
        "One data-collection campaign's definition, signals collected, ECU coverage, and assigned vehicles",
      breadcrumbs: [
        ROOT_CRUMB,
        DATA_MODEL_CRUMB,
        { text: "Data Collection Campaigns", href: "/data-model/data-collection-campaigns" },
        { text: "Detail", href: pathname },
      ],
    };
  }

  // /data-model/critical-events/:eventId — one rule's detail (critical events T4.6; branch
  // added by prompt 267, the route shipped in 9518bddc5 without one).
  if (pathname.startsWith("/data-model/critical-events/")) {
    return {
      title: "Critical event detail",
      description:
        "One rule's condition, inputs, clear rule, spoken instruction and per-car coverage",
      breadcrumbs: [
        ROOT_CRUMB,
        DATA_MODEL_CRUMB,
        { text: "Critical Events", href: "/data-model/critical-events" },
        { text: "Detail", href: pathname },
      ],
    };
  }

  // /sales/data-products/:productId — product detail (stub pass 2026-09-14 extension).
  // The description names the page's five tabs; the Subscribe tab was removed (CS data
  // products 5.1), so it names no subscribe action.
  if (pathname.startsWith("/sales/data-products/")) {
    return {
      title: "Data product detail",
      description:
        "One product's details, signals, subscribers, coverage and delivery",
      breadcrumbs: [
        ROOT_CRUMB,
        SALES_CRUMB,
        { text: "Data Products", href: "/sales/data-products" },
        { text: "Detail", href: pathname },
      ],
    };
  }

  return FALLBACK_CONFIG;
}
